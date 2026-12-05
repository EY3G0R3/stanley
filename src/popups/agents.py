"""Claude Code and Codex quota."""

import os
import time
from datetime import datetime

from gi.repository import Gtk

from common import C, Panel, button, clear, draw_bar, hbox, label, launch, pill, run_async, vbox


class Agents(Panel):
    """Weekly quota per agent, from the files ~/bin/agent-quota writes, and
    which one is the default: the agent `ide` starts and the bar shows."""
    icon, title = "󰚩", "Agents"
    AGENTS = (("claude", "Claude Code"), ("codex", "Codex"))
    DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "agent-quota")

    DEFAULT = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"),
                           "omarchy/defaults/agent")

    WEEK = 7 * 86400
    MIN_FORECAST_SECONDS = 15 * 60

    COMMON = (
        "From the user, via the stanley Agents popup: where did my {name} tokens go? "
        "Look at usage since {since}, the start of the current weekly quota window "
        "(now at {percent}%). {data} Break it down per Dwight task (dwight task list, "
        "then dwight task usage -t ID --since ...) and per session, including "
        "sessions that belong to no task. Show the top consumers in a short ranked "
        "table with tokens, share of the total, model, and what the work was. "
        "Compare with the previous window, {previous} to {since}: total tokens, and "
        "what grew or shrank. Then name what drove the cost, ranked by measured "
        "tokens, with the number behind each driver and roughly what fixing it would "
        "save. Give a tip only where the data shows a real lever; if nothing stands "
        "out, say so and skip the tips. Read only; change nothing.")
    DATA = {
        "claude": "Claude Code transcripts are ~/.claude/projects/<cwd>/<session>.jsonl; "
                  "each assistant message carries usage (input, output, cache_read and "
                  "cache_creation input tokens) and the model. Count subagent sidechains "
                  "too.",
        "codex": "Codex rollouts are ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl; "
                 "token_count events carry cumulative total_token_usage (input, "
                 "cached_input, output, reasoning_output), so take the last one per "
                 "session.",
    }

    def __init__(self, app):
        super().__init__(app)
        self.fetched = False

    def investigate(self, agent, name, percent, reset):
        """Open a tab with a fresh agent of the same kind, asked where its tokens went."""
        start = reset - self.WEEK if reset > time.time() else time.time() - self.WEEK
        since, previous = (datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")
                           for t in (start, start - self.WEEK))
        prompt = self.COMMON.format(name=name, since=since, previous=previous, percent=percent,
                                    data=self.DATA[agent])
        # Without a socket, Dwight opens the tab in the main Sprinkles window
        # (unix:@dwight-main), starting it if needed. Drop any inherited kitty
        # target so the tab cannot land elsewhere.
        launch(["env", "-u", "KITTY_LISTEN_ON", "-u", "KITTY_WINDOW_ID",
                "dwight", "project", "open", os.path.expanduser("~"), "--new",
                "--agent", agent, "--prompt", prompt])
        self.app.quit()

    def default(self):
        try:
            return "codex" if open(self.DEFAULT).read().strip() == "codex" else "claude"
        except OSError:
            return "claude"

    def choose(self, agent):
        """Make agent the default, as `ide --use` does; the bar follows next tick."""
        os.makedirs(os.path.dirname(self.DEFAULT), exist_ok=True)
        tmp = self.DEFAULT + ".tmp"
        with open(tmp, "w") as f:
            f.write(agent + "\n")
        os.replace(tmp, self.DEFAULT)
        self.refresh()

    @classmethod
    def margin(cls, percent, reset, now):
        """The bar's text for this agent, such as "+12hrs": how many hours the
        quota outlasts (+) or falls short of (-) the reset at the average rate
        so far. None where the bar shows nothing. Same rule as the agents
        block in src/blocks/agents.rs."""
        elapsed = now - (reset - cls.WEEK)
        if not 0 < percent <= 100 or reset <= now or elapsed < cls.MIN_FORECAST_SECONDS:
            return None
        hours = round((elapsed * 100 / percent - cls.WEEK) / 3600)
        return f"{hours:+}hrs" if hours else "0hrs"

    @staticmethod
    def bar(name, frac, color):
        """A thin bar with a short label, so the tokens and time bars line up."""
        area = Gtk.DrawingArea(content_height=10, hexpand=True, valign=Gtk.Align.CENTER)
        area.set_draw_func(lambda _a, cr, w, h: draw_bar(cr, w, h, frac, color))
        name = label(name, "sub")
        # Wide enough for the longest label, so both bars start and end together.
        name.set_width_chars(len("tokens"))
        return hbox(name, area)

    def refresh(self):
        clear(self.body)
        self.sub.set_text("Weekly usage")
        chosen = self.default()
        now = time.time()
        # The default first; sorted() keeps the rest in their usual order.
        for agent, name in sorted(self.AGENTS, key=lambda a: a[0] != chosen):
            try:
                percent, reset = (int(x) for x in open(os.path.join(self.DIR, agent)).read().split())
            except (OSError, ValueError):
                continue
            left = reset - now
            over = False
            if left <= 0:
                percent, week, when = 0, 0, "reset, waiting for new numbers"
            else:
                week = min(1, max(0, 1 - left / self.WEEK))
                d, h, m = int(left // 86400), int(left % 86400 // 3600), int(left % 3600 // 60)
                countdown = f"{d}d {h}h" if d else f"{h}h {m}m"
                reset_at = time.strftime("%a %-I:%M %p", time.localtime(reset))
                if percent >= 100:
                    when = f"resets in {countdown} · {reset_at}"
                else:
                    start = reset - self.WEEK
                    elapsed = now - start
                    if percent == 0:
                        pace = "no measurable usage yet"
                    elif elapsed < self.MIN_FORECAST_SECONDS:
                        pace = "too early to tell"
                    elif (forecast := percent / week) <= 100:
                        pace = f"at this rate: {round(forecast)}% by reset"
                    else:
                        over = True
                        out = start + elapsed * 100 / percent
                        pace = time.strftime("at this rate: out %a %-I:%M %p", time.localtime(out))
                    if (margin := self.margin(percent, reset, now)) is not None:
                        pace = margin + " · " + pace
                    when = f"{pace} · resets {reset_at} · in {countdown}"
            frac = percent / 100
            color = C["bad"] if frac >= .9 else C["warn"] if over else C["ok"]
            box = vbox(6)
            # A small magnifier: a text button drew more attention than the number.
            investigate = button("\U000f0349", lambda a=agent, n=name, p=percent, r=reset:
                                 self.investigate(a, n, p, r), css="ic")
            investigate.set_valign(Gtk.Align.CENTER)
            # The default wears an accent pill, apart from the red and green
            # of the quota; the other offers to take its place.
            if agent == chosen:
                pick = pill("default", "accent")
            else:
                pick = button("make default", lambda a=agent: self.choose(a), css="btn")
                pick.add_css_class("small")
            pick.set_valign(Gtk.Align.CENTER)
            box.append(hbox(label(name, "name"), pick, label("", expand=True), investigate,
                            label(f"{percent}%", "big")))
            box.append(self.bar("tokens", frac, color))
            box.append(self.bar("time", week, C["muted"]))
            box.append(label(when, "sub"))
            self.body.append(box)
        if self.body.get_first_child() is None:
            self.body.append(label("No quota yet: is agent-quota.timer running?", "sub"))
        # The files can be up to thirty minutes old; fetch once on open.
        if not self.fetched:
            self.fetched = True
            run_async(["agent-quota"], lambda *_: self.refresh())
