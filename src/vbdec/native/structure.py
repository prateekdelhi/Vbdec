"""Turn the lifted control-flow graph back into structured VB.

``If``/``Else`` come from the immediate post-dominator of each condition,
loops from back edges (``Do`` ... ``Loop`` with ``Exit Do``); anything that
does not fit is kept with labels and ``GoTo``.
"""
from __future__ import annotations

from .expr import negate

EXIT = -1


class Structurer:
    def __init__(self, succs: dict[int, list[int]], conds: dict[int, object], stmts: dict[int, list[str]],
                 entry: int, exit_word: str = "Sub"):
        self.succs = succs  # node -> [taken, fallthrough] or [next] or []
        self.conds = conds  # node -> condition of the jump to succs[0]
        self.stmts = stmts  # node -> rendered statements
        self.entry = entry
        self.exit_word = exit_word
        self.emitted: set[int] = set()
        self.labels: set[int] = set()
        self.ipdom = self._post_dominators()
        self.loops = self._loops()

    # ---- analysis ------------------------------------------------------------------------
    def _nodes(self) -> list[int]:
        seen, order, todo = set(), [], [self.entry]
        while todo:
            n = todo.pop()
            if n in seen or n == EXIT:
                continue
            seen.add(n)
            order.append(n)
            todo.extend(self.succs.get(n, []))
        return order

    def _post_dominators(self) -> dict[int, int]:
        nodes = self._nodes()
        preds: dict[int, list[int]] = {n: [] for n in nodes}
        preds[EXIT] = []
        for n in nodes:
            for s in self.succs.get(n, []) or [EXIT]:
                preds.setdefault(s, []).append(n)
        for n in nodes:
            if not self.succs.get(n):
                self.succs[n] = []
        # iterative post-dominator sets (graphs are small)
        allset = set(nodes) | {EXIT}
        pdom = {n: set(allset) for n in nodes}
        pdom[EXIT] = {EXIT}
        changed = True
        while changed:
            changed = False
            for n in reversed(nodes):
                ss = self.succs[n] or [EXIT]
                new = set.intersection(*(pdom.get(s, {s}) for s in ss)) | {n}
                if new != pdom[n]:
                    pdom[n] = new
                    changed = True
        ipdom = {}
        for n in nodes:
            cands = pdom[n] - {n}
            # the immediate one is post-dominated by all the others
            best = None
            for c in cands:
                if all(o == c or o in pdom.get(c, {c}) for o in cands):
                    best = c
                    break
            ipdom[n] = best if best is not None else EXIT
        return ipdom

    def _loops(self) -> dict[int, set[int]]:
        """Loop header -> nodes of its natural loop."""
        loops: dict[int, set[int]] = {}
        state: dict[int, int] = {}
        back: list[tuple[int, int]] = []
        stack = [(self.entry, iter(self.succs.get(self.entry, [])))]
        state[self.entry] = 1
        while stack:
            n, it = stack[-1]
            nxt = next(it, None)
            if nxt is None:
                state[n] = 2
                stack.pop()
                continue
            if nxt == EXIT:
                continue
            if state.get(nxt) == 1:
                back.append((n, nxt))
            elif nxt not in state:
                state[nxt] = 1
                stack.append((nxt, iter(self.succs.get(nxt, []))))
        preds: dict[int, list[int]] = {}
        for n, ss in self.succs.items():
            for s in ss:
                preds.setdefault(s, []).append(n)
        for tail, head in back:
            body = loops.setdefault(head, {head})
            todo = [tail]
            while todo:
                x = todo.pop()
                if x in body:
                    continue
                body.add(x)
                todo.extend(preds.get(x, []))
        return loops

    def _follow(self, head: int) -> int:
        body = self.loops[head]
        outs = sorted({s for n in body for s in self.succs.get(n, []) if s not in body})
        if not outs:
            return EXIT
        real = [o for o in outs if o != EXIT]
        if len(outs) == 1 or not real:
            return outs[0]
        # prefer the exit that post-dominates the header
        p = self.ipdom.get(head)
        while p is not None and p != EXIT and p in body:
            p = self.ipdom.get(p)
        if p in outs:
            return p
        return min(real)

    # ---- emission ------------------------------------------------------------------------
    def render(self) -> list[str]:
        out: list[str] = []
        self._emit(self.entry, EXIT, None, out, 1)
        return self._place_labels(out)

    def render_from(self, node: int) -> list[str]:
        out: list[str] = []
        self._emit(node, EXIT, None, out, 1)
        return self._place_labels(out)

    def _place_labels(self, out: list[str]) -> list[str]:
        res = []
        for ln in out:
            if ln.startswith("\0label "):
                n = int(ln.split()[1])
                if n in self.labels:
                    res.append(f"L{n:X}:")
                continue
            res.append(ln)
        return res

    def _emit(self, n, stop, loop, out: list[str], depth: int) -> None:
        pad = "    " * depth
        guard = 0
        while n != stop:
            guard += 1
            if guard > 10000:
                break
            if n == EXIT:
                out.append(f"{pad}Exit {self.exit_word}")
                return
            if loop is not None:
                head, follow = loop
                if n == head:
                    return  # next iteration
                if n == follow:
                    out.append(f"{pad}Exit Do")
                    return
            if n in self.emitted:
                self.labels.add(n)
                out.append(f"{pad}GoTo L{n:X}")
                return
            if n in self.loops and (loop is None or loop[0] != n):
                follow = self._follow(n)
                out.append(f"{pad}Do")
                self._emit_loop_body(n, (n, follow), out, depth + 1)
                out.append(f"{pad}Loop")
                n = follow
                continue
            self.emitted.add(n)
            out.append(f"\0label {n}")
            out.extend(pad + s for s in self.stmts.get(n, []))
            ss = self.succs.get(n, [])
            sw = self.conds.get(n)
            if isinstance(sw, tuple) and sw[0] == "switch":
                n = self._emit_switch(n, sw, loop, out, depth)
                continue
            if len(ss) == 2:
                taken, fall = ss
                cond = self.conds.get(n)
                join = self.ipdom.get(n, EXIT)
                if loop is not None and join not in self.loops.get(loop[0], set()) and join != loop[1]:
                    join = loop[1] if loop[1] in (taken, fall) else join
                if fall == join:
                    out.append(f"{pad}If {cond} Then")
                    self._emit(taken, join, loop, out, depth + 1)
                elif taken == join:
                    out.append(f"{pad}If {negate(cond)} Then")
                    self._emit(fall, join, loop, out, depth + 1)
                else:
                    out.append(f"{pad}If {negate(cond)} Then")
                    self._emit(fall, join, loop, out, depth + 1)
                    out.append(f"{pad}Else")
                    self._emit(taken, join, loop, out, depth + 1)
                out.append(f"{pad}End If")
                n = join
                continue
            n = ss[0] if ss else EXIT

    def _emit_switch(self, n, sw, loop, out, depth) -> int:
        pad = "    " * depth
        _, expr, base, ncases, has_default = sw
        ss = self.succs[n]
        cases, default = ss[:ncases], (ss[ncases] if has_default else None)
        join = self.ipdom.get(n, EXIT)
        groups: dict[int, list[int]] = {}
        for i, t in enumerate(cases):
            if t == default:
                continue
            groups.setdefault(t, []).append(base + i)
        out.append(f"{pad}Select Case {expr}")
        for t in sorted(groups, key=lambda t: groups[t][0]):
            if t == join:
                continue
            vals = groups[t]
            out.append(f"{pad}    Case {', '.join(str(v) for v in vals)}")
            self._emit(t, join, loop, out, depth + 2)
        if default is not None and default != join:
            out.append(f"{pad}    Case Else")
            self._emit(default, join, loop, out, depth + 2)
        out.append(f"{pad}End Select")
        return join

    def _emit_loop_body(self, head, loop, out, depth) -> None:
        pad = "    " * depth
        self.emitted.add(head)
        out.append(f"\0label {head}")
        out.extend(pad + s for s in self.stmts.get(head, []))
        ss = self.succs.get(head, [])
        _, follow = loop
        if len(ss) == 2:
            taken, fall = ss
            cond = self.conds.get(head)
            if taken == follow or taken == EXIT:
                out.append(f"{pad}If {cond} Then Exit Do")
                self._emit(fall, head, loop, out, depth)
                return
            if fall == follow or fall == EXIT:
                out.append(f"{pad}If {negate(cond)} Then Exit Do")
                self._emit(taken, head, loop, out, depth)
                return
            join = self.ipdom.get(head, EXIT)
            out.append(f"{pad}If {negate(cond)} Then")
            self._emit(fall, join, loop, out, depth + 1)
            out.append(f"{pad}Else")
            self._emit(taken, join, loop, out, depth + 1)
            out.append(f"{pad}End If")
            self._emit(join, head, loop, out, depth)
            return
        if ss:
            self._emit(ss[0], head, loop, out, depth)
