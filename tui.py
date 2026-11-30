import asyncio
import curses
import time
from core.engine import fmt_num


async def run_curses_tui(bot, stop_event: asyncio.Event) -> None:
    stdscr = curses.initscr()
    curses.noecho()
    curses.cbreak()
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.keypad(True)

    if curses.has_colors():
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)     # Headers
        curses.init_pair(2, curses.COLOR_GREEN, -1)    # Connected / Positive
        curses.init_pair(3, curses.COLOR_YELLOW, -1)   # AI / Highlights
        curses.init_pair(4, curses.COLOR_RED, -1)      # Disconnected / Alerts

    try:
        while not stop_event.is_set():
            ch = stdscr.getch()
            if ch in (ord("q"), ord("Q")):
                bot.engine.save()
                stop_event.set()
                break
            elif ch in (ord("r"), ord("R")):
                mods = bot.load_plugins(reload_existing=True)
                bot.engine.log_event(f"[TUI] Hot-reloaded plugins: {', '.join(mods)}")
            elif ch in (ord("a"), ord("A")):
                alert = bot.engine.step_ai_factions()
                bot.engine.save()
                bot.engine.log_event("[TUI] Manual AI faction tick executed.")
                if alert:
                    for chan in bot.config["channels"]:
                        await bot.privmsg(chan, alert)
            elif ch in (ord("s"), ord("S")):
                bot.engine.save()
                bot.engine.log_event("[TUI] Manual atomic state save completed.")

            _draw_screen(stdscr, bot)
            await asyncio.sleep(0.25)
    finally:
        curses.nocbreak()
        stdscr.keypad(False)
        curses.echo()
        curses.endwin()


def _draw_screen(stdscr, bot) -> None:
    stdscr.erase()
    max_y, max_x = stdscr.getmaxyx()
    if max_y < 12 or max_x < 50:
        stdscr.addstr(0, 0, "Terminal too small (min 50x12)")
        stdscr.refresh()
        return

    # Header bar
    status = "CONNECTED" if bot.connected else "RECONNECTING"
    status_attr = curses.color_pair(2) if bot.connected else curses.color_pair(4)
    title = f" IRC EMPIRE IDLE CONSOLE | {bot.config['nick']} @ {bot.config['host']} "
    stdscr.addstr(0, 0, title[: max_x - 1], curses.color_pair(1) | curses.A_BOLD)
    if len(title) + len(status) + 3 < max_x:
        stdscr.addstr(0, len(title) + 1, f"[{status}]", status_attr | curses.A_BOLD)

    # Controls bar
    controls = "Hotkeys: [R] Reload Plugins | [A] Force AI Tick | [S] Save State | [Q] Quit"
    stdscr.addstr(1, 0, controls[: max_x - 1], curses.A_DIM)
    stdscr.hline(2, 0, curses.ACS_HLINE, max_x - 1)

    # Empire Table Header
    col_hdr = f"{'OWNER / ID':<16} {'EMPIRE NAME':<22} {'TYPE':<6} {'DM':>4} {'CREDITS':>10} {'ORE':>10} {'ENERGY':>10} {'FLEET':>7}"
    stdscr.addstr(3, 0, col_hdr[: max_x - 1], curses.A_BOLD)

    empires = sorted(
        bot.engine.empires.values(),
        key=lambda e: (e.dark_matter, e.credits + e.ore + e.energy),
        reverse=True,
    )

    table_max_rows = max(3, (max_y // 2) - 4)
    row = 4
    for emp in empires[:table_max_rows]:
        bot.engine.sync_empire(emp.owner)
        etype = "AI" if emp.is_ai else "HUMAN"
        attr = curses.color_pair(3) if emp.is_ai else curses.A_NORMAL
        line = (
            f"{emp.owner[:15]:<16} {emp.name[:21]:<22} {etype:<6} "
            f"{emp.dark_matter:>4} {fmt_num(emp.credits):>10} {fmt_num(emp.ore):>10} "
            f"{fmt_num(emp.energy):>10} {int(emp.ships):>7}"
        )
        stdscr.addstr(row, 0, line[: max_x - 1], attr)
        row += 1

    # Event Log Pane
    log_start = row + 1
    if log_start + 2 < max_y:
        stdscr.hline(log_start, 0, curses.ACS_HLINE, max_x - 1)
        stdscr.addstr(log_start + 1, 0, "LIVE EVENT & COMBAT LOG:", curses.color_pair(1) | curses.A_BOLD)
        avail_lines = max_y - (log_start + 2)
        recent = list(bot.engine.events)[-avail_lines:]
        for idx, ev in enumerate(recent):
            y = log_start + 2 + idx
            if y < max_y:
                stdscr.addstr(y, 0, ev[: max_x - 1])

    stdscr.refresh()
