# -*- coding: utf-8 -*-
"""Time every task on every host and write a report, so each run shows where the time went."""
from __future__ import absolute_import, division, print_function

import json
import os
import time

from ansible.plugins.callback import CallbackBase

__metaclass__ = type

DOCUMENTATION = """
    name: step_timer
    type: aggregate
    short_description: per-task, per-host timing report
    description:
      - Records how long every task took on every host and its status, prints the slowest tasks at the end and writes
        ansible/reports/run-<stamp>.md and .json (the same idea as the ATP's timing section).
    requirements:
      - enable in ansible.cfg (callbacks_enabled = step_timer)
"""


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "aggregate"
    CALLBACK_NAME = "step_timer"
    CALLBACK_NEEDS_ENABLED = True

    def __init__(self):
        super(CallbackModule, self).__init__()
        self.t0 = time.time()
        self.play = ""
        self.tasks = []            # [{play, name, start, hosts: {host: [status, seconds]}}]
        self.current = None
        self.started = {}
        self.check = False
        self.playbook = ""

    def v2_playbook_on_start(self, playbook):
        self.playbook = os.path.basename(playbook._file_name)

    def v2_playbook_on_play_start(self, play):
        self.play = play.get_name()
        try:
            self.check = bool(play.check_mode) or self.check
        except AttributeError:
            pass

    def _start(self, task):
        self.current = dict(play=self.play, name=task.get_name(), start=time.time(), hosts={})
        self.tasks.append(self.current)

    def v2_playbook_on_task_start(self, task, is_conditional):
        self._start(task)

    def v2_playbook_on_handler_task_start(self, task):
        self._start(task)

    def _done(self, result, status):
        if self.current is not None:
            self.current["hosts"][result._host.get_name()] = [status, round(time.time() - self.current["start"], 2)]

    def v2_runner_on_ok(self, result):
        self._done(result, "changed" if result._result.get("changed") else "ok")

    def v2_runner_on_failed(self, result, ignore_errors=False):
        self._done(result, "ignored" if ignore_errors else "failed")

    def v2_runner_on_skipped(self, result):
        self._done(result, "skipped")

    def v2_runner_on_unreachable(self, result):
        self._done(result, "unreachable")

    def v2_playbook_on_stats(self, stats):
        wall = time.time() - self.t0
        rows = []
        for t in self.tasks:
            if not t["hosts"]:
                continue
            slow = max(v[1] for v in t["hosts"].values())
            counts = {}
            for st, _ in t["hosts"].values():
                counts[st] = counts.get(st, 0) + 1
            rows.append(dict(play=t["play"], task=t["name"], slowest_s=slow, hosts=t["hosts"], counts=counts))
        top = sorted(rows, key=lambda r: -r["slowest_s"])[:5]
        self._display.banner("STEP TIMER (wall %.1f s)" % wall)
        for r in top:
            self._display.display("  %6.1f s  %-60s %s" % (r["slowest_s"], r["task"][:60],
                                                         ", ".join("%d %s" % (v, k) for k, v in sorted(r["counts"].items()))))
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        out = os.path.join(here, "reports")
        try:
            os.makedirs(out, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            base = os.path.join(out, "run-%s" % stamp)
            with open(base + ".json", "w") as f:
                json.dump(dict(playbook=self.playbook, wall_s=round(wall, 1), tasks=rows), f, indent=2)
            md = ["# Ansible run %s: %s" % (stamp, self.playbook), "", "Wall time: **%.1f s**." % wall, "",
                  "## Slowest tasks (the next delay to remove)", "", "| Task | Slowest host (s) | Results |", "|---|---|---|"]
            md += ["| %s | %.1f | %s |" % (r["task"], r["slowest_s"], ", ".join("%d %s" % (v, k) for k, v in sorted(r["counts"].items())))
                   for r in top]
            md += ["", "## Every task", "", "| Play | Task | Slowest (s) | Results |", "|---|---|---|---|"]
            md += ["| %s | %s | %.1f | %s |" % (r["play"], r["task"], r["slowest_s"],
                                               ", ".join("%d %s" % (v, k) for k, v in sorted(r["counts"].items()))) for r in rows]
            with open(base + ".md", "w") as f:
                f.write("\n".join(md) + "\n")
            self._display.display("  report: ansible/reports/run-%s.md" % stamp)
        except OSError as e:
            self._display.warning("step_timer: could not write the report: %s" % e)
