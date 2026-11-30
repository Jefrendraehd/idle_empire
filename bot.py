
#!/usr/bin/env python3
import asyncio
import base64
import importlib
import os
import pkgutil
import ssl
import sys
from typing import Callable, Dict, List, Optional

import plugins
from core.engine import IdleEmpireEngine
from core.irc_colors import good, tag, TEAL
from core.rate_limiter import TokenBucketRateLimiter
from tui import run_curses_tui

CONFIG = {
    "host": os.getenv("IRC_HOST", "irc.libera.chat"),
    "port": int(os.getenv("IRC_PORT", "6667")),
    "use_tls": os.getenv("IRC_TLS", "true").lower() == "false",
    "nick": os.getenv("IRC_NICK", "EmpireIdleBot"),
    "user": os.getenv("IRC_USER", "empireidle"),
    "realname": "IRC Empire Idle Engine",
    "sasl_user": os.getenv("IRC_SASL_USER", ""),
    "sasl_pass": os.getenv("IRC_SASL_PASS", ""),
    "channels": ["#empire-idle"],
    "admins": ["Jefren", "TheWizard"],                 
    "prefix": "!",
    "ai_tick_seconds": int(os.getenv("AI_TICK_SECONDS", "300")),
    "rate_limit_per_sec": float(os.getenv("IRC_RATE_LIMIT", "1.5")),
    "rate_burst_lines": float(os.getenv("IRC_RATE_BURST", "4.0")),
}


#{a.strip().lower() for a in os.getenv("IRC_ADMINS", "").split(",") if a.strip()},

#[c.strip() for c in os.getenv("IRC_CHANNELS", "#empire-idle").split(",") if c.strip()],

class ModularIRCEmpireBot:
    def __init__(self, engine: IdleEmpireEngine):
        self.engine = engine
        self.config = CONFIG
        self.commands: Dict[str, Callable] = {}
        self.loaded_modules: Dict[str, object] = {}
        self.writer: Optional[asyncio.StreamWriter] = None
        self.connected: bool = False
        self.send_queue: asyncio.Queue[str] = asyncio.Queue(maxsize=200)
        self.limiter = TokenBucketRateLimiter(
            rate=CONFIG["rate_limit_per_sec"],
            capacity=CONFIG["rate_burst_lines"],
        )

    def register_command(self, name: str, handler: Callable) -> None:
        self.commands[name.lower()] = handler

    def load_plugins(self, reload_existing: bool = False) -> List[str]:
        self.commands.clear()
        reloaded = []
        for _, mod_name, _ in pkgutil.iter_modules(plugins.__path__, plugins.__name__ + "."):
            if reload_existing and mod_name in self.loaded_modules:
                mod = importlib.reload(self.loaded_modules[mod_name])
            else:
                mod = importlib.import_module(mod_name)
            self.loaded_modules[mod_name] = mod
            if hasattr(mod, "register"):
                mod.register(self)
                reloaded.append(mod_name.split(".")[-1])
        return reloaded

    async def send_raw_immediate(self, line: str) -> None:
        """Bypass rate limiter for protocol-critical handshake and PONG frames."""
        if self.writer and not self.writer.is_closing():
            self.writer.write(f"{line}\r\n".encode("utf-8"))
            await self.writer.drain()

    async def privmsg(self, target: str, text: str) -> None:
        """Enqueue outbound chat messages safely (truncating to IRC 420-byte payload limit)."""
        safe_text = text.replace("\r", " ").replace("\n", " ")[:420]
        raw_cmd = f"PRIVMSG {target} :{safe_text}"
        if self.send_queue.full():
            try:
                self.send_queue.get_nowait()  # Drop oldest queued message under extreme backpressure
            except asyncio.QueueEmpty:
                pass
        await self.send_queue.put(raw_cmd)

    async def outbound_sender_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                raw_line = await asyncio.wait_for(self.send_queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            await self.limiter.acquire(1.0)
            if self.connected:
                await self.send_raw_immediate(raw_line)
            self.send_queue.task_done()

    async def background_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=CONFIG["ai_tick_seconds"])
            except asyncio.TimeoutError:
                alert = self.engine.step_ai_factions()
                self.engine.save()
                if alert and self.connected:
                    for chan in CONFIG["channels"]:
                        await self.privmsg(chan, alert)

    async def connect_and_run(self, stop_event: asyncio.Event) -> None:
        backoff = 5
        while not stop_event.is_set():
            try:
                ssl_ctx = ssl.create_default_context() if CONFIG["use_tls"] else None
                reader, self.writer = await asyncio.open_connection(
                    CONFIG["host"], CONFIG["port"], ssl=ssl_ctx
                )
                self.connected = True
                self.engine.log_event(f"Connected to {CONFIG['host']}:{CONFIG['port']}")
                backoff = 5

                if CONFIG["sasl_user"] and CONFIG["sasl_pass"]:
                    await self.send_raw_immediate("CAP REQ :sasl")
                await self.send_raw_immediate(f"NICK {CONFIG['nick']}")
                await self.send_raw_immediate(f"USER {CONFIG['user']} 0 * :{CONFIG['realname']}")

                while not reader.at_eof() and not stop_event.is_set():
                    raw = await reader.readline()
                    if not raw:
                        break
                    await self.handle_line(raw.decode("utf-8", errors="replace").strip())

            except Exception as exc:
                self.engine.log_event(f"IRC connection error: {exc}")
            finally:
                self.connected = False
                if self.writer:
                    self.writer.close()
                self.engine.save()
                if not stop_event.is_set():
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 300)

    async def handle_line(self, line: str) -> None:
        if line.startswith("PING "):
            await self.send_raw_immediate(f"PONG {line[5:]}")
            return

        parts = line.split(" ")
        if len(parts) < 2:
            return

        if parts == "CAP" and "ACK" in parts and "sasl" in line:
            await self.send_raw_immediate("AUTHENTICATE PLAIN")
        elif parts == "AUTHENTICATE" and parts == "+":
            token = f"\0{CONFIG['sasl_user']}\0{CONFIG['sasl_pass']}".encode("utf-8")
            await self.send_raw_immediate(f"AUTHENTICATE {base64.b64encode(token).decode('ascii')}")
        elif parts == "903":
            await self.send_raw_immediate("CAP END")
        elif parts == "001":
            for chan in CONFIG["channels"]:
                await self.send_raw_immediate(f"JOIN {chan}")

        elif parts == "PRIVMSG" and len(parts) >= 4:
            sender = parts[1:].split("!")
            target = parts
            msg = " ".join(parts[3:])[1:]
            reply_to = sender if target == CONFIG["nick"] else target

            if not msg.startswith(CONFIG["prefix"]):
                return
            tokens = msg[len(CONFIG["prefix"]):].strip().split()
            if not tokens:
                return
            cmd, args = tokens.lower(), tokens[1:]

            if cmd == "reload":
                if CONFIG["admins"] and sender.lower() not in CONFIG["admins"]:
                    await self.privmsg(reply_to, f"{sender}: Unauthorized.")
                    return
                mods = self.load_plugins(reload_existing=True)
                self.engine.log_event(f"{sender} hot-reloaded plugins: {', '.join(mods)}")
                await self.privmsg(
                    reply_to, f"{tag('HOT-RELOAD', TEAL)} Reloaded: {good(', '.join(mods))}"
                )
                return

            handler = self.commands.get(cmd)
            if handler:
                for out in handler(self.engine, sender, args):
                    await self.privmsg(reply_to, out)


async def main() -> None:
    use_tui = "--tui" in sys.argv or os.getenv("ENABLE_TUI", "false").lower() == "true"
    engine = IdleEmpireEngine("empire_idle_state.json")
    bot = ModularIRCEmpireBot(engine)
    mods = bot.load_plugins()
    engine.log_event(f"Loaded plugins: {', '.join(mods)}")

    stop_event = asyncio.Event()
    tasks = [
        asyncio.create_task(bot.connect_and_run(stop_event)),
        asyncio.create_task(bot.outbound_sender_loop(stop_event)),
        asyncio.create_task(bot.background_loop(stop_event)),
    ]
    if use_tui:
        tasks.append(asyncio.create_task(run_curses_tui(bot, stop_event)))
    else:
        print(f"[BOOT] Running headless. Loaded plugins: {', '.join(mods)}")

    await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[SHUTDOWN] Saved state and exited.")





#!