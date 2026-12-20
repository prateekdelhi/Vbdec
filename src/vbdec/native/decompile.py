"""Native procedure -> VB source."""
from __future__ import annotations

import re
from dataclasses import replace

from ..disasm import NORETURN, Disassembler, Line
from ..pe import PEError
from ..vb6.members import MemberTables
from ..vb6.objcalls import ObjectCallResolver
from ..vb6.procedures import Procedure
from ..vb6.project import VBProject
from .expr import Call, Const, Def, Expr, Member, Name, Ref, peek, strip, walk
from .lifter import Block, Lifter, Signature, Stmt, _State
from .structure import EXIT, Structurer

# Event parameters (VB6 standard controls and forms)
EVENT_PARAMS = {
    "KeyDown": ["KeyCode As Integer", "Shift As Integer"],
    "KeyUp": ["KeyCode As Integer", "Shift As Integer"],
    "KeyPress": ["KeyAscii As Integer"],
    "MouseDown": ["Button As Integer", "Shift As Integer", "X As Single", "Y As Single"],
    "MouseUp": ["Button As Integer", "Shift As Integer", "X As Single", "Y As Single"],
    "MouseMove": ["Button As Integer", "Shift As Integer", "X As Single", "Y As Single"],
    "Unload": ["Cancel As Integer"],
    "QueryUnload": ["Cancel As Integer", "UnloadMode As Integer"],
    "DragDrop": ["Source As Control", "X As Single", "Y As Single"],
    "DragOver": ["Source As Control", "X As Single", "Y As Single", "State As Integer"],
    "Validate": ["Cancel As Boolean"],
    "ItemCheck": ["Item As Integer"],
    "LinkError": ["LinkErr As Integer"],
    "OLECompleteDrag": ["Effect As Long"],
    "Scroll": [],
}


class NativeDecompiler:
    def __init__(self, project: VBProject, procs: list[Procedure], tables: MemberTables | None = None,
                 resolver: ObjectCallResolver | None = None):
        self.project = project
        self.procs = procs
        self.dis = Disassembler(project.image)
        self.calls = resolver or ObjectCallResolver(project, procs, tables)
        self._sigs: dict[int, Signature] = {}
        self._lines: dict[int, list[Line]] = {}
        self._handlers: dict[int, dict[int, int]] = {}
        self.arrays = self._control_arrays()

    def _control_arrays(self) -> set[str]:
        out = set()
        for obj in self.project.objects:
            if obj.form is not None:
                for c in obj.form.root.walk():
                    if c.array_index is not None:
                        out.add(f"{obj.name}.{c.name}".lower())
        return out

    def lines(self, proc: Procedure) -> list[Line]:
        if proc.address not in self._lines:
            self._lines[proc.address] = self.dis.procedure(proc.address)
            self._handlers[proc.address] = dict(self.dis.error_handlers)
        return self._lines[proc.address]

    # ---- signatures ------------------------------------------------------------------------
    def signature(self, proc: Procedure) -> Signature:
        if proc.address in self._sigs:
            return self._sigs[proc.address]
        sig = Signature([])
        try:
            lines = self.lines(proc)
        except PEError:
            self._sigs[proc.address] = sig
            return sig
        rets = [ln for ln in lines if ln.mnemonic == "ret" and ln.operands]
        sig.has_me = proc.obj.kind != "Module"
        me = 1 if sig.has_me else 0
        nbytes = max((int(ln.operands, 0) for ln in rets), default=4 * me)
        n = max(nbytes // 4 - me, 0)
        # a Function copies its result into the last (hidden) parameter in the epilogue
        last = 4 + 4 * (n + me)
        if not sig.has_me:
            # a module Function loads its result into eax (or st0) in the epilogue,
            # between the exception frame's restore and ``ret``
            for i, ln in enumerate(lines):
                if ln.mnemonic != "ret":
                    continue
                for prev in reversed(lines[max(0, i - 9):i]):
                    m = re.match(r"^(?:eax|ax), (?:dword|word) ptr \[ebp - (0x[0-9a-f]+|\d+)\]$", prev.operands)
                    if prev.mnemonic in ("mov", "movsx", "movzx") and m:
                        sig.is_function = sig.eax_return = True
                        sig.ret_slot = -int(m.group(1), 0)
                        break
                    if prev.mnemonic == "fld" and re.match(r"^(?:dword|qword) ptr \[ebp - ", prev.operands):
                        sig.is_function = sig.eax_return = True
                        sig.ret_slot = -int(prev.operands.rsplit("- ", 1)[1].rstrip("]"), 0)
                        break
                if sig.eax_return:
                    break
        if n >= 1 and sig.has_me:
            for i in range(len(lines) - 1, -1, -1):
                ln = lines[i]
                m = re.match(r"^(?:dword|word|byte) ptr \[(e\w\w)\], (e?\w\w)$", ln.operands)
                if ln.mnemonic != "mov" or not m:
                    continue
                ptr = m.group(1)
                loads = [p for p in lines[max(0, i - 12):i] if p.mnemonic == "mov" and re.match(
                    rf"^{ptr}, dword ptr \[ebp \+ (0x[0-9a-f]+|\d+)\]$", p.operands)]
                if loads and int(loads[-1].operands.rsplit("+ ", 1)[1].rstrip("]"), 0) == last:
                    sig.is_function = True
                    sig.ret_slot = self._slot_of(lines, ln, m.group(2))
                    break
        names = []
        from ..vb6.components import signature_record

        found = signature_record(self.project, proc, self._vtable_of(proc), by_index=False)
        sig.record = found[0] if found else None
        if sig.record is not None:
            rec = sig.record
            if rec.returns and n == len(rec.params) + 1:
                sig.is_function = True
            elif not rec.returns and rec.invoke != 1 and n == len(rec.params):
                sig.is_function = False
        count = n - (1 if sig.is_function and not sig.eax_return else 0)
        from ..vb6.components import stack_slots

        rec = sig.record
        is_array = proc.is_event and f"{proc.obj.name}.{proc.name.rsplit('_', 1)[0]}".lower() in self.arrays
        real = rec is not None and not any(p.name == f"p{k + 1}" for k, p in enumerate(rec.params))
        if rec is not None and not is_array and sum(stack_slots(p) for p in rec.params) == count:
            # a ByVal Double takes two slots: the second one gets a name of its own
            names = []
            for k, p in enumerate(rec.params):
                base = p.name if real else f"p{k + 1}"
                names.append(base)
                names += [f"{base}_{j}" for j in range(1, stack_slots(p))]
            sig.decl = [p if real else replace(p, name=f"p{k + 1}") for k, p in enumerate(rec.params)]
        elif proc.is_event:
            ev = proc.name.rsplit("_", 1)[-1]
            names = [p.split(" ")[0] for p in EVENT_PARAMS.get(ev, [])]
            ctl = proc.name.rsplit("_", 1)[0]
            if f"{proc.obj.name}.{ctl}".lower() in self.arrays:
                names = ["Index"] + names
            if len(names) != count:
                names = []
        if not names:
            names = [f"p{i + 1}" for i in range(count)]
        sig.params = names
        self._sigs[proc.address] = sig
        return sig

    def _vtable_of(self, proc: Procedure) -> int | None:
        lay = self.calls.layouts.get(id(proc.obj))
        if lay is None:
            return None
        return next((vt for vt, pr in lay.methods.items() if pr is proc), None)

    @staticmethod
    def _slot_of(lines: list[Line], store: Line, reg: str) -> int | None:
        """The frame slot whose value ``reg`` holds at ``store`` (``mov reg, [ebp - x]`` before it)."""
        idx = lines.index(store)
        for ln in reversed(lines[max(0, idx - 12):idx]):
            m = re.match(rf"^{reg}, (?:dword|word) ptr \[ebp - (0x[0-9a-f]+|\d+)\]$", ln.operands)
            if ln.mnemonic in ("mov", "movsx", "movzx") and m:
                return -int(m.group(1), 0)
        return None

    def header(self, proc: Procedure) -> str:
        sig = self.signature(proc)
        kind = "Function" if sig.is_function else "Sub"
        scope = "Private" if proc.is_event or proc.name.startswith("Proc_") else "Public"
        params = list(sig.params)
        rec = getattr(sig, "record", None)
        if rec is not None and sig.decl is not None:
            from ..vb6.components import implemented_interface

            impl = implemented_interface(self.project, proc)
            if impl:
                scope = "Private"
            if rec.invoke in (1, 2, 3) and (impl or not proc.is_event):
                kind = {1: "Property Get", 2: "Property Let", 3: "Property Set"}[rec.invoke]
            params = [p.decl() for p in sig.decl]
            ret = f" As {rec.returns}" if rec.returns and kind in ("Function", "Property Get") else ""
            return f"{scope} {kind} {proc.name}({', '.join(params)}){ret}", kind.split()[0] if " " in kind else kind
        if proc.is_event:
            ev = proc.name.rsplit("_", 1)[-1]
            typed = EVENT_PARAMS.get(ev, [])
            ctl = proc.name.rsplit("_", 1)[0]
            if f"{proc.obj.name}.{ctl}".lower() in self.arrays:
                typed = ["Index As Integer"] + typed
            if len(typed) == len(params):
                params = typed
        return f"{scope} {kind} {proc.name}({', '.join(params)})", kind

    # ---- decompiling ------------------------------------------------------------------------
    def decompile(self, proc: Procedure) -> str:
        head, kind = self.header(proc)
        try:
            body = self.body(proc, kind)
        except Exception as exc:  # never lose the whole view over one procedure
            body = [f"    ' could not decompile this procedure: {exc}"]
        return "\n".join([head] + _locals(body) + body + [f"End {kind}"]) + "\n"

    def body(self, proc: Procedure, kind: str = "Sub") -> list[str]:
        lines = self.lines(proc)
        sig = self.signature(proc)
        notes = self.calls.resolve(proc, lines)
        lifter = Lifter(self.project.image, self.dis.imports, notes, self.signature, self.dis,
                        proc.name, sig.params, sig.ret_slot,
                        {v.offset: v.name for v in proc.obj.public_vars})
        lifter.has_me = sig.has_me
        lifter.class_names = {o.descriptor.lp_object_info: o.name for o in self.project.objects
                              if o.descriptor.lp_object_info}
        blocks = self._blocks(lines)
        handlers = self._handlers.get(proc.address, {})
        for idx, addr in handlers.items():
            if addr in blocks:
                blocks[addr].handler = idx
        self._lift(lifter, blocks, lines[0].address)
        stmts = self._finish(lifter, blocks, proc)
        succs, conds = self._simplify(blocks, stmts)
        st = Structurer(succs, conds, stmts, lines[0].address, kind)
        out = _else_ifs(_for_loops(st.render()))
        for idx, addr in sorted(handlers.items()):
            if addr not in blocks:
                continue
            node = self._follow_empty(addr, blocks, stmts)
            if out and out[-1].strip() != f"Exit {kind}":
                out.append(f"    Exit {kind}")
            out.append("")
            out.append(f"ErrHandler{idx if idx != 1 else ''}:")
            if node != EXIT:
                st.emitted.discard(node)
                out.extend(st.render_from(node))
        return [ln for ln in out if ln is not None]

    def _blocks(self, lines: list[Line]) -> dict[int, Block]:
        blocks: dict[int, Block] = {}
        cur: list[Line] = []
        starts = []
        for i, ln in enumerate(lines):
            new = not cur or ln.label or (cur and cur[-1].address + len(cur[-1].raw) != ln.address)
            prev = cur[-1] if cur else None
            if prev is not None and (prev.mnemonic.startswith("j") or prev.mnemonic.startswith("ret")
                                     or (prev.mnemonic == "call" and prev.comment in NORETURN)):
                new = True
            if new and cur:
                blocks[cur[0].address] = Block(cur[0].address, cur)
                starts.append(cur[0].address)
                cur = []
            cur.append(ln)
        if cur:
            blocks[cur[0].address] = Block(cur[0].address, cur)
            starts.append(cur[0].address)
        for i, s in enumerate(starts):
            b = blocks[s]
            last = b.lines[-1]
            nxt = starts[i + 1] if i + 1 < len(starts) else None
            if nxt is not None and last.address + len(last.raw) != nxt:
                nxt = None
            mn = last.mnemonic
            tgt = None
            if mn.startswith("j") and last.operands.startswith("0x"):
                tgt = int(last.operands, 16)
            if mn == "jmp" and last.table:
                b.succs = list(last.table)
                b.switch = Name("?")
                continue
            if mn == "jmp":
                prevln = b.lines[-2] if len(b.lines) > 1 else None
                if prevln is not None and prevln.mnemonic == "push" and prevln.operands.startswith("0x"):
                    b.exit = True
                elif tgt in blocks or tgt is not None:
                    b.succs = [tgt]
                else:
                    b.exit = True
            elif mn.startswith("j"):
                b.succs = [tgt, nxt] if mn not in ("jo", "jno", "jp", "jnp", "jpe", "jpo") else [nxt]
            elif mn.startswith("ret") or (mn == "call" and last.comment in NORETURN):
                b.exit = True
            elif nxt is not None:
                b.succs = [nxt]
            else:
                b.exit = True
        # Pentium FDIV check: "cmp [flag], 0 / jne adjust" -> the plain fdiv path
        for b in blocks.values():
            if len(b.succs) == 2 and b.succs[0] in blocks and any(
                    ln.mnemonic == "call" and ln.comment.startswith("_adj_f") for ln in blocks[b.succs[0]].lines):
                b.succs = [b.succs[1]]
        # "cmp idx, N / ja default / jmp [idx*4 + table]": the range check is the Case Else
        for b in blocks.values():
            if len(b.succs) == 2 and b.lines[-1].mnemonic in ("ja", "jae") and b.succs[1] in blocks:
                sw = blocks[b.succs[1]]
                if sw.switch is not None and len(sw.lines) == 1:
                    sw.default = b.succs[0]
                    b.succs = [sw.start]
        return blocks

    def _lift(self, lifter: Lifter, blocks: dict[int, Block], entry: int) -> None:
        self._merged: set[int] = set()
        incoming: dict[int, list[_State]] = {entry: [_State()]}
        roots = {entry} | {b.start for b in blocks.values() if b.handler is not None}
        all_lines = sorted((ln for b in blocks.values() for ln in b.lines), key=lambda ln: ln.address)
        counters = _register_counters(blocks)
        reg_vars: dict[tuple[int, str], str] = {}
        for start in sorted(blocks):
            b = blocks[start]
            ins = incoming.pop(start, [])
            if not ins and start not in roots and not any(
                    start in (x.succs or []) and x.start > start for x in blocks.values()):
                continue  # unreachable (e.g. the FDIV workaround path)
            st = _State.meet(ins, lambda off, b=b: _reads_first(all_lines, b.start, off)) if ins else _State()
            if st.merged is not None:
                self._merged.add(st.merged)
            for r, off in counters.get(start, []):
                # a loop counter kept in a register: name it after the slot it is saved in,
                # set it before the loop and update it where the loop jumps back
                pre = [x for x in blocks.values() if start in x.succs and x.start < start]
                if len(pre) == 1 and isinstance(st.regs.get(r), Expr):
                    d = lifter.new_def(("slot", off), lifter.value(st.regs[r]), lifter.slot_label(off))
                    d.pinned = True
                    pre[0].stmts.append(Stmt("def", d))
                    pre[0].writes.add(off)
                    st.regs[r] = Name(lifter.slot_label(off))
                    st.mem[off] = st.regs[r]
            for r, off in counters.get(-start, []):
                if off is None:
                    # a counter that never leaves its register: give it a name of its own
                    pre = [x for x in blocks.values() if start in x.succs and x.start < start]
                    v = st.regs.get(r)
                    if len(pre) == 1 and isinstance(v, Expr) and not isinstance(v, Name):
                        name = f"i{len(reg_vars) + 1 if reg_vars else ''}"
                        reg_vars[(start, r)] = name
                        d = lifter.new_def(("loop", name), lifter.value(v), name)
                        d.pinned = True
                        pre[0].stmts.append(Stmt("def", d))
                        st.regs[r] = Name(name)
                    continue
                # a register the loop keeps in step with a frame slot: read it as that variable
                v, m = st.regs.get(r), st.mem.get(off)
                if isinstance(v, Expr) and isinstance(m, Expr) and (
                        v is peek(m) or _same_value(v, peek(m)) or v is m):
                    st.regs[r] = m
            lifter.run_block(st, b)
            for h in b.succs:
                if h is None or h > start:
                    continue
                for r, off in counters.get(-h, []):
                    name = reg_vars.get((h, r)) if off is None else None
                    v = st.regs.get(r)
                    if name and isinstance(v, Expr) and not (isinstance(v, Name) and v.text == name):
                        d = lifter.new_def(("loop", name), lifter.value(v), name)
                        d.pinned = True
                        b.stmts.append(Stmt("def", d))
                for r, off in counters.get(h, []):
                    v = st.regs.get(r)
                    if isinstance(v, Expr) and not (isinstance(v, Name) and v.text == lifter.slot_label(off)):
                        d = lifter.new_def(("slot", off), lifter.value(v), lifter.slot_label(off))
                        d.pinned = True
                        b.stmts.append(Stmt("def", d))
                        b.writes.add(off)
            last = b.lines[-1]
            if b.switch is not None:
                b.switch, b.case_base = lifter.selector(st, last)
            elif len(b.succs) == 2:
                cond = lifter.branch(st, last.mnemonic)
                b.cond = cond
            for i, s in enumerate(b.succs):
                if s is not None and s > start:
                    out = st.copy()
                    if len(b.succs) == 2 and b.cond is not None:
                        out.path = (start, b.cond, i == 0)
                    elif len(b.lines) > 4 or any(ln.mnemonic == "call" for ln in b.lines) or len(b.succs) == 2:
                        out.path = None  # only short constant-setting arms form a boolean diamond
                    incoming.setdefault(s, []).append(out)
            # pass state into the next block even when it is only reached by a forward jump
        # leave conditions as given

    def _finish(self, lifter: Lifter, blocks: dict[int, Block], proc: Procedure) -> dict[int, list[str]]:
        """Decide which definitions are shown, and render each block's statements."""
        defs = lifter.defs
        for d in defs:
            d.uses = 0
            if d.key[0] == "slot" and lifter.ret_slot is not None and d.key[1] == lifter.ret_slot:
                d.pinned = True

        def count(e, k=1):
            for node in walk(e):
                if isinstance(node, Ref):
                    node.d.uses += k

        roots = []
        for b in blocks.values():
            for s in b.stmts:
                if s.kind == "def":
                    continue
                for e in (s.target, s.value):
                    if e is not None:
                        roots.append(e)
            if b.cond is not None and b.start not in self._merged:
                roots.append(b.cond)
            if b.switch is not None:
                roots.append(b.switch)
        for d in defs:
            count(d.expr)
        for e in roots:
            count(e)
        carried = self._loop_carried(blocks)
        for d in defs:
            if d.key[0] == "slot" and d.key[1] in carried and not d.prologue:
                d.pinned = True
        dead: set[int] = set()
        changed = True
        while changed:
            changed = False
            for d in defs:
                if id(d) in dead or d.uses > 0 or d.pinned or d.expr.effect:
                    continue
                dead.add(id(d))
                count(d.expr, -1)
                changed = True
        for d in defs:
            if d.prologue and d.uses == 1 and isinstance(d.expr, Const) and isinstance(d.expr.value, str):
                d.inline = True  # a literal set up while the locals were being cleared
                continue
            if id(d) in dead or d.prologue:
                continue
            temp = d.key[0] == "call" or d.key[1] not in carried
            if d.uses == 1 and temp and not d.pinned:
                d.inline = True
        self._keep_call_order(blocks, dead)
        out: dict[int, list[str]] = {}
        for start, b in blocks.items():
            lines = []
            for s in b.stmts:
                text = self._stmt(s, dead)
                if text:
                    lines.append(text)
            out[start] = lines
        return out

    def _keep_call_order(self, blocks: dict[int, Block], dead: set[int]) -> None:
        """A call result is shown inline only when no statement runs between the call and its use."""

        def calls(e) -> bool:
            return any(isinstance(n, Call) and n.effect for n in walk(e))

        def shown(d: Def) -> bool:
            return not (id(d) in dead or d.prologue or d.inline) and (d.uses > 0 or d.pinned or d.expr.effect)

        def empty(b: Block) -> bool:
            return all(s.kind == "def" and not shown(s.d) for s in b.stmts) and b.switch is None and not b.exit

        def after(b: Block):
            """The block that follows ``b`` when ``b`` does not really branch."""
            seen = set()
            if b.switch is not None or b.exit:
                return None
            ss = [x for x in b.succs if x is not None]
            nxt = set()
            for x in ss:
                while x in blocks and x not in seen and empty(blocks[x]) and len(blocks[x].succs) >= 1 \
                        and (blocks[x].cond is None or x in self._merged or len(set(blocks[x].succs)) == 1):
                    seen.add(x)
                    x = blocks[x].succs[-1] if blocks[x].succs[-1] is not None else None
                nxt.add(x)
            if len(nxt) != 1 or (len(ss) == 2 and b.cond is not None and b.start not in self._merged
                                 and len(set(ss)) == 2 and len(nxt) != 1):
                return None
            n = nxt.pop()
            return n if n in blocks and n > b.start else None

        incoming: dict[int, dict] = {}
        conflict: set[int] = set()
        for start in sorted(blocks):
            b = blocks[start]
            pending: dict[int, Def] = incoming.pop(start, {}) if start not in conflict else {}

            def touch(e) -> bool:
                hit = False
                if e is not None:
                    for node in walk(e):
                        if isinstance(node, Ref) and id(node.d) in pending:
                            del pending[id(node.d)]
                            hit = True
                return hit

            def barrier(p=None):
                for d in (p if p is not None else pending).values():
                    d.inline = False
                    d.pinned = True
                (p if p is not None else pending).clear()

            for s in b.stmts:
                if s.kind == "def":
                    d = s.d
                    if id(d) in dead or d.prologue:
                        continue
                    hit = touch(d.expr)
                    if not d.inline:
                        if shown(d):
                            barrier()
                        continue
                    if hit or calls(d.expr):
                        pending[id(d)] = d
                    continue
                touch(s.target)
                touch(s.value)
                barrier()
            if b.start not in self._merged:
                touch(b.cond)
            touch(b.switch)
            if not pending:
                continue
            nxt = after(b) if (b.cond is None or b.start in self._merged
                               or len(set(x for x in b.succs)) == 1 or self._diamond(b, blocks, empty)) else None
            if nxt is None or nxt in incoming or nxt in conflict:
                if nxt in incoming:
                    barrier(incoming.pop(nxt))
                    conflict.add(nxt)
                barrier()
            else:
                incoming[nxt] = dict(pending)
        for p in incoming.values():
            barrier(p)

    @staticmethod
    def _diamond(b: Block, blocks: dict[int, Block], empty) -> bool:
        """Both arms of ``b``'s branch are empty and meet again (an error check)."""
        ends = set()
        for x in b.succs:
            seen = set()
            while x in blocks and x not in seen and empty(blocks[x]) and len(blocks[x].succs) == 1:
                seen.add(x)
                x = blocks[x].succs[0]
            ends.add(x)
        return len(ends) == 1

    @staticmethod
    def _loop_carried(blocks: dict[int, Block]) -> set[int]:
        """Slots whose value flows around a loop: live at the loop header and written in the loop."""
        preds: dict[int, list[int]] = {}
        for b in blocks.values():
            for s in b.succs:
                if s is not None:
                    preds.setdefault(s, []).append(b.start)
        live: dict[int, set] = {x: set() for x in blocks}
        changed = True
        while changed:
            changed = False
            for x in sorted(blocks, reverse=True):
                bx = blocks[x]
                lo = set()
                for s in bx.succs:
                    if s in live:
                        lo |= live[s]
                new = bx.reads_up | (lo - bx.writes)
                if new != live[x]:
                    live[x] = new
                    changed = True
        out: set[int] = set()
        for b in blocks.values():
            for h in b.succs:
                if h is None or h > b.start or h not in blocks:
                    continue
                body, todo = {h}, [b.start]
                while todo:
                    x = todo.pop()
                    if x in body or x not in blocks:
                        continue
                    body.add(x)
                    todo.extend(preds.get(x, []))
                writes = set().union(*(blocks[x].writes for x in body))
                out |= live[h] & writes
        return out

    def _stmt(self, s: Stmt, dead: set[int]) -> str | None:
        if s.kind == "raw":
            return s.text
        if s.kind == "def":
            d = s.d
            if id(d) in dead or d.prologue or d.inline:
                return None
            if d.uses == 0 and not d.pinned:
                return _as_statement(d.expr) if d.expr.effect else None
            return f"{'Set ' if s.is_set else ''}{d.name} = {d.expr.render()}"
        if s.kind == "assign":
            return f"{'Set ' if s.is_set else ''}{s.target.render()} = {s.value.render()}"
        if s.kind == "expr":
            return _as_statement(s.value)
        return None

    def _follow_empty(self, n, blocks, stmts) -> int:
        seen = set()
        while n is not None and n != EXIT and n not in seen:
            seen.add(n)
            b = blocks.get(n)
            if b is None:
                return EXIT
            if stmts.get(n):
                return n
            if b.exit:
                return EXIT
            if len(b.succs) == 1:
                n = b.succs[0]
                continue
            if len(b.succs) == 2 and b.cond is None:
                n = b.succs[-1]
                continue
            return n
        return EXIT if n is None else n

    def _simplify(self, blocks: dict[int, Block], stmts: dict[int, list[str]]):
        succs: dict[int, list[int]] = {}
        conds: dict[int, object] = {}
        for start, b in blocks.items():
            if b.exit:
                succs[start] = [EXIT]
                continue
            if b.switch is not None:
                cases = [self._follow_empty(t, blocks, stmts) for t in b.succs]
                default = self._follow_empty(b.default, blocks, stmts) if b.default is not None else None
                succs[start] = cases + ([default] if default is not None else [])
                conds[start] = ("switch", b.switch, b.case_base, len(cases), default is not None)
                continue
            ss = [self._follow_empty(s, blocks, stmts) if s is not None else EXIT for s in b.succs]
            if len(ss) == 2:
                if b.cond is None or ss[0] == ss[1] or start in self._merged:
                    ss = [ss[1]]
                else:
                    conds[start] = b.cond
            succs[start] = ss
        self._merge_conditions(succs, conds, stmts)
        return succs, conds

    @staticmethod
    def _merge_conditions(succs, conds, stmts) -> None:
        """``If a Or b`` / ``If a And b`` compiled as chains of jumps into the same place."""
        from .expr import Bin, negate

        preds: dict[int, list[int]] = {}
        for n, ss in succs.items():
            for x in ss:
                preds.setdefault(x, []).append(n)
        changed = True
        while changed:
            changed = False
            for a in list(succs):
                ca = conds.get(a)
                if ca is None or isinstance(ca, tuple) or len(succs[a]) != 2:
                    continue
                t, b = succs[a]
                for first in (True, False):
                    x, y = (t, b) if first else (b, t)  # x: shared target, y: second test
                    cb = conds.get(y)
                    if y == a or cb is None or isinstance(cb, tuple) or len(succs.get(y, [])) != 2 \
                            or stmts.get(y) or preds.get(y, []) != [a]:
                        continue
                    yt, yf = succs[y]
                    lhs = ca if first else negate(ca)  # condition of going to x from a
                    if yt == x:
                        new, other = Bin("Or", lhs, cb), yf
                    elif yf == x:
                        new, other = Bin("Or", lhs, negate(cb)), yt
                    else:
                        continue
                    conds[a] = new
                    succs[a] = [x, other]
                    for z in succs[y]:
                        if z in preds and y in preds[z]:
                            preds[z].remove(y)
                    preds.setdefault(other, []).append(a)
                    if x in preds and a not in preds[x]:
                        preds[x].append(a)
                    succs[y] = []
                    conds.pop(y, None)
                    changed = True
                    break


def _as_statement(e) -> str:
    s = strip(e)
    if isinstance(s, Call):
        if s.func.startswith("Call "):
            return f"{s.func}({', '.join(a.render() for a in s.args)})" if s.args else s.func
        return f"{s.func} {', '.join(a.render() for a in s.args)}".rstrip()
    if isinstance(s, Member) and s.args:
        base = f"{s.obj.render()}.{s.name}" if s.obj is not None else s.name
        return f"{base} {', '.join(a.render() for a in s.args)}"
    return s.render()


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _for_loops(lines: list[str]) -> list[str]:
    """Turn ``i = a / Do / If i > b Then Exit Do / ... / i = i + s / Loop`` into a For...Next loop."""
    out = [ln for ln in lines if ln is not None]
    i = 0
    while i < len(out):
        if out[i].strip() != "Do" or i == 0 or i + 1 >= len(out):
            i += 1
            continue
        ind = _indent(out[i])
        test = re.match(r"^If (.+) ([<>]) (.+) Then Exit Do$", out[i + 1].strip())
        end = next((k for k in range(i + 1, len(out)) if _indent(out[k]) <= ind), None)
        if not (test and end is not None and out[end].strip() == "Loop" and _indent(out[end]) == ind
                and _indent(out[i + 1]) == ind + 4):
            i += 1
            continue
        # the lines just before the loop: "var = start", maybe with "limit = expr" next to it
        before = [k for k in (i - 1, i - 2) if k >= 0 and _indent(out[k]) == ind]
        assigns = {}
        for k in before:
            m = re.match(r"^(\w+) = (.+)$", out[k].strip())
            if not m:
                break
            assigns[m.group(1)] = (k, m.group(2))
        lhs, rel, rhs = test.groups()
        var, limit = (lhs, rhs) if rel == ">" else (rhs, lhs)  # var > limit, or limit < var
        step_up = True
        if var not in assigns:
            var, limit = (lhs, rhs) if rel == "<" else (rhs, lhs)  # var < limit, or limit > var: Step -n
            step_up = False
        if var not in assigns:
            i += 1
            continue
        drop = [assigns[var][0]]
        if limit in assigns and re.fullmatch(r"var_[0-9A-F]+", limit) and \
                not any(re.search(rf"\b{limit}\b", ln) for ln in out[i + 2:end]):
            drop.append(assigns[limit][0])
            limit = assigns[limit][1]
        for name, (k, expr) in assigns.items():
            if name != var and expr == limit and k not in drop and re.fullmatch(r"var_[0-9A-F]+", name) and \
                    not any(re.search(rf"\b{name}\b", ln) for ln in out[i + 2:end]):
                drop.append(k)  # the limit, saved once before the loop
        last = out[end - 1].strip()
        step = None
        for pat in (rf"^{var} = {var} \+ (.+)$", rf"^{var} = (.+) \+ {var}$"):
            m = re.match(pat, last)
            if m:
                step = m.group(1)
        m = re.match(rf"^{var} = {var} - (.+)$", last)
        if m:
            step = "-" + m.group(1)
        if step is None or _indent(out[end - 1]) != ind + 4 or not re.fullmatch(r"-?[\w.]+", step) \
                or step.startswith("-") == step_up:
            i += 1
            continue
        body = out[i + 2:end - 1]
        depth = 0
        for k, ln in enumerate(body):
            t = ln.strip()
            if t == "Do" or t.startswith("Do ") or t.startswith("For "):
                depth += 1
            elif t == "Loop" or t.startswith("Loop ") or t.startswith("Next"):
                depth -= 1
            elif depth == 0 and (t == "Exit Do" or t.endswith(" Then Exit Do")):
                body[k] = ln.replace("Exit Do", "Exit For")
        start_val = assigns[var][1]
        head = f"{' ' * ind}For {var} = {start_val} To {limit}" + ("" if step == "1" else f" Step {step}")
        first = min(drop)
        keep = [out[k] for k in range(first, i) if k not in drop]
        out[first:end + 1] = keep + [head] + body + [f"{' ' * ind}Next"]
        i = first + len(keep) + 1
    return out


def _else_ifs(lines: list[str]) -> list[str]:
    """``Else`` holding nothing but one block ``If`` becomes ``ElseIf``."""
    out = [ln for ln in lines if ln is not None]
    changed = True
    while changed:
        changed = False
        for i, line in enumerate(out):
            if line.strip() != "Else" or i + 2 >= len(out):
                continue
            ind = _indent(line)
            m = re.match(r"^If (.+) Then$", out[i + 1].strip())
            if not m or _indent(out[i + 1]) != ind + 4:
                continue
            k = None
            for j in range(i + 2, len(out)):
                if _indent(out[j]) > ind + 4:
                    continue
                t = out[j].strip()
                if _indent(out[j]) == ind + 4 and (t == "Else" or t.startswith("ElseIf ")):
                    continue
                if _indent(out[j]) == ind + 4 and t == "End If":
                    k = j
                break
            if k is None or k + 1 >= len(out) or out[k + 1].strip() != "End If" or _indent(out[k + 1]) != ind:
                continue
            inner = [ln[4:] if ln.startswith("    ") else ln for ln in out[i + 2:k]]
            out[i:k + 1] = [f"{' ' * ind}ElseIf {m.group(1)} Then"] + inner
            changed = True
            break
    return out


def _reads_first(lines: list[Line], start: int, off: int) -> bool:
    """From address ``start`` on, slot ``off`` is next read as a compiler temporary
    (a dword or its address), not written and not read as a 16-bit Integer variable."""
    def slot(o):
        return f"[ebp - 0x{-o:x}]" if o < 0 else f"[ebp + 0x{o:x}]"

    text, header = slot(off), slot(off - 8)  # the value of a Variant whose type word is at off - 8
    for ln in lines:
        if ln.address < start:
            continue
        if ln.mnemonic == "lea" and header in ln.operands:
            return True
        if text not in ln.operands:
            continue
        dst = ln.operands.split(",")[0]
        if ln.mnemonic == "mov" and text in dst:
            return False
        return "word ptr " + text not in ln.operands or "dword ptr " + text in ln.operands
    return False


_REG_WRITERS = {"mov", "movsx", "movzx", "add", "sub", "inc", "dec", "lea", "xor", "or", "and", "neg", "imul",
                "sbb", "adc", "pop", "not", "shl", "shr", "sar"}
_REG_FAMILY = {"eax": ("eax", "ax", "al"), "ecx": ("ecx", "cx", "cl"), "edx": ("edx", "dx", "dl"),
               "ebx": ("ebx", "bx", "bl"), "esi": ("esi", "si"), "edi": ("edi", "di")}


def _register_counters(blocks: dict[int, Block]) -> dict[int, list[tuple[str, int]]]:
    """Loop headers whose counter lives in a register that the header saves to a frame slot:
    ``header -> [(register, slot)]``."""
    preds: dict[int, list[int]] = {}
    for b in blocks.values():
        for s in b.succs:
            if s is not None:
                preds.setdefault(s, []).append(b.start)
    out: dict[int, list[tuple[str, int]]] = {}
    for b in blocks.values():
        for h in b.succs:
            if h is None or h > b.start or h not in blocks:
                continue
            body, todo = {h}, [b.start]
            while todo:
                x = todo.pop()
                if x in body or x not in blocks:
                    continue
                body.add(x)
                todo.extend(preds.get(x, []))
            written = set()
            for x in body:
                for ln in blocks[x].lines:
                    if ln.mnemonic in _REG_WRITERS:
                        dst = ln.operands.split(",")[0].strip()
                        for fam, names in _REG_FAMILY.items():
                            if dst in names:
                                written.add(fam)
            hdr = blocks[h]
            # registers that the latch reloads from (or saves to) a frame slot before jumping back
            live_in: set[str] = set()
            wrote: set[str] = set()
            for ln in hdr.lines:
                ops = [o.strip() for o in ln.operands.split(",")]
                srcs = ops[1:] if ln.mnemonic in _REG_WRITERS and ln.mnemonic != "mov" or ln.mnemonic == "mov" \
                    else ops
                if ln.mnemonic in _REG_WRITERS and ln.mnemonic not in ("mov", "movsx", "movzx", "lea", "pop"):
                    srcs = ops
                for fam, names in _REG_FAMILY.items():
                    if fam not in wrote and any(re.search(rf"\b{n}\b", o) for o in srcs for n in names):
                        live_in.add(fam)
                if ln.mnemonic in _REG_WRITERS and ops:
                    for fam, names in _REG_FAMILY.items():
                        if ops[0] in names:
                            wrote.add(fam)
            done: set[str] = set()
            for ln in reversed(b.lines):
                ops = [o.strip() for o in ln.operands.split(",")]
                for fam, names in _REG_FAMILY.items():
                    if fam in done or fam not in live_in or fam not in written:
                        continue
                    if ln.mnemonic == "mov" and len(ops) == 2 and ops[1] in names and "[ebp - 0x" in ops[0]:
                        off = -int(ops[0].split("0x")[1].rstrip("]"), 16)
                        out.setdefault(-h, []).append((fam, off))
                        done.add(fam)
                    elif ln.mnemonic in _REG_WRITERS and ops and ops[0] in names:
                        if ln.mnemonic == "mov" and len(ops) == 2 and "[ebp - 0x" in ops[1]:
                            off = -int(ops[1].split("0x")[1].rstrip("]"), 16)
                            out.setdefault(-h, []).append((fam, off))
                        elif not any(f == fam for f, _o in out.get(h, [])):
                            out.setdefault(-h, []).append((fam, None))  # kept in the register only
                        done.add(fam)
            seen_write: set[str] = set()
            for ln in hdr.lines:
                ops = [o.strip() for o in ln.operands.split(",")]
                if ln.mnemonic == "mov" and len(ops) == 2 and "[ebp - 0x" in ops[0]:
                    for fam, names in _REG_FAMILY.items():
                        if ops[1] in names and fam in written and fam not in seen_write:
                            off = -int(ops[0].split("0x")[1].rstrip("]"), 16)
                            if (fam, off) not in out.get(h, []):
                                out.setdefault(h, []).append((fam, off))
                if ln.mnemonic in _REG_WRITERS and ops:
                    for fam, names in _REG_FAMILY.items():
                        if ops[0] in names:
                            seen_write.add(fam)
    return out


def _same_value(a, b) -> bool:
    if isinstance(a, Const) and isinstance(b, Const):
        return a.value == b.value and type(a.value) is type(b.value)
    return isinstance(a, Expr) and isinstance(b, Expr) and a.render() == b.render()


def _locals(body: list[str]) -> list[str]:
    """``Dim`` lines for the local variables the body uses."""
    text = "\n".join(body)
    names = set(re.findall(r"\bvar_[0-9A-F]+\b", text))
    names |= set(re.findall(r"^\s*For (i\d*) = ", text, re.M))
    if not names:
        return []
    order = sorted(names, key=lambda n: (not n.startswith("i"), int(n[4:], 16) if n.startswith("var_") else n))
    return [f"    Dim {', '.join(order)}"]
