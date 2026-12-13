"""A small GSC (game script) interpreter for host-side GSC menus on the stand-in engine.

Host menus such as Zhiva BO1Host do not draw themselves: they inject a GSC script as a rawfile and the game's
script VM runs it; the menu is made of HUD elements (createFontString / createIcon / setPoint ...). The stand-in has
no script VM, so this module provides one that is good enough for menu scripts:

  * parser for the GSC syntax menus use (functions, if/else, for, while, switch, return, wait, waittill / notify /
    endon, `self thread f()`, `::f` / `[[ptr]]()` calls, arrays, structs, vectors, string concatenation)
  * cooperative threads on game time (wait, waittill, notify, endon)
  * entities: level, the host player, structs, HUD elements; button queries read the session's pad
  * the _hud_util helpers (createFontString, createIcon, setPoint ...) are native
  * HUD elements are turned into DrawCmds (640x480 virtual screen, align / horzAlign / vertAlign, sort order)

Builtins that only matter in a real match (weapons, physics, stats ...) return undefined and are listed once in the
session log ("gsc: builtin X not emulated").
"""
from __future__ import annotations

import random
import re

from ..model import DrawCmd

# ---------------------------------------------------------------------------------------------------- lexer
_OPS = ["::", "==", "!=", "<=", ">=", "&&", "||", "++", "--", "+=", "-=", "*=", "/=", "%=", "|=", "&=", "^=",
        "<<", ">>"]
_TOKEN = re.compile(r"""
    (?P<ws>\s+|//[^\n]*|/\*.*?\*/|/\#|\#/|\#(?:include|using_animtree|using|inline)[^\n]*)
  | (?P<num>\d+\.\d*|\.\d+|\d+)
  | (?P<str>&?"(?:\\.|[^"\\])*")
  | (?P<id>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<op>::|==|!=|<=|>=|&&|\|\||\+\+|--|\+=|-=|\*=|/=|%=|\|=|&=|\^=|<<|>>|[-+*/%<>=!~&|^()\[\]{}.,;:?\\])
""", re.S | re.X)


class GscError(Exception):
    pass


def tokenize(src):
    toks = []
    pos = 0
    n = len(src)
    while pos < n:
        m = _TOKEN.match(src, pos)
        if not m:
            raise GscError(f"bad character {src[pos]!r} at {pos}")
        pos = m.end()
        kind = m.lastgroup
        if kind == "ws":
            continue
        v = m.group(kind)
        if kind == "num":
            toks.append(("num", float(v) if "." in v else int(v)))
        elif kind == "str":
            loc = v.startswith("&")
            body = v[2:-1] if loc else v[1:-1]
            body = re.sub(r"\\(.)", lambda mm: {"n": "\n", "t": "\t"}.get(mm.group(1), mm.group(1)), body)
            toks.append(("str", body))
        elif kind == "id":
            toks.append(("id", v))
        else:
            toks.append(("op", v))
    toks.append(("eof", None))
    return toks


# ---------------------------------------------------------------------------------------------------- parser
_BINPREC = {"||": 1, "&&": 2, "|": 3, "^": 4, "&": 5, "==": 6, "!=": 6, "<": 7, ">": 7, "<=": 7, ">=": 7,
            "<<": 8, ">>": 8, "+": 9, "-": 9, "*": 10, "/": 10, "%": 10}
_KEYWORDS = {"if", "else", "for", "while", "switch", "case", "default", "break", "continue", "return", "wait",
             "thread", "childthread", "waittillframeend", "foreach", "in"}


class Parser:
    def __init__(self, toks):
        self.t = toks
        self.i = 0

    def peek(self, k=0):
        return self.t[self.i + k]

    def next(self):
        tok = self.t[self.i]
        self.i += 1
        return tok

    def is_op(self, v, k=0):
        tok = self.t[self.i + k]
        return tok[0] == "op" and tok[1] == v

    def is_id(self, v=None, k=0):
        tok = self.t[self.i + k]
        return tok[0] == "id" and (v is None or tok[1].lower() == v)

    def expect(self, v):
        tok = self.next()
        if tok[0] != "op" or tok[1] != v:
            raise GscError(f"expected {v!r}, got {tok[1]!r} (token {self.i})")
        return tok

    def ident(self):
        tok = self.next()
        if tok[0] != "id":
            raise GscError(f"expected a name, got {tok[1]!r} (token {self.i})")
        return tok[1]

    # -------------------------------------------------------------- file
    def parse_file(self):
        funcs = {}
        while self.peek()[0] != "eof":
            name = self.ident()
            self.expect("(")
            params = []
            while not self.is_op(")"):
                params.append(self.ident().lower())
                if self.is_op(","):
                    self.next()
            self.expect(")")
            body = self.block()
            funcs[name.lower()] = (params, body)
        return funcs

    def block(self):
        self.expect("{")
        out = []
        while not self.is_op("}"):
            out.append(self.stmt())
        self.expect("}")
        return ("block", out)

    # -------------------------------------------------------------- statements
    def stmt(self):
        tok = self.peek()
        if tok[0] == "op":
            if tok[1] == "{":
                return self.block()
            if tok[1] == ";":
                self.next()
                return ("block", [])
        if tok[0] == "id":
            kw = tok[1].lower()
            if kw == "if":
                self.next()
                self.expect("(")
                c = self.expr()
                self.expect(")")
                a = self.stmt()
                b = None
                if self.is_id("else"):
                    self.next()
                    b = self.stmt()
                return ("if", c, a, b)
            if kw == "while":
                self.next()
                self.expect("(")
                c = self.expr()
                self.expect(")")
                return ("for", None, c, None, self.stmt())
            if kw == "for":
                self.next()
                self.expect("(")
                init = None if self.is_op(";") else self.simple()
                self.expect(";")
                cond = None if self.is_op(";") else self.expr()
                self.expect(";")
                post = None if self.is_op(")") else self.simple()
                self.expect(")")
                return ("for", init, cond, post, self.stmt())
            if kw == "foreach":
                self.next()
                self.expect("(")
                var = self.ident().lower()
                if not self.is_id("in"):
                    raise GscError("foreach without in")
                self.next()
                arr = self.expr()
                self.expect(")")
                return ("foreach", var, arr, self.stmt())
            if kw == "switch":
                self.next()
                self.expect("(")
                v = self.expr()
                self.expect(")")
                self.expect("{")
                body = []          # list of ("case", expr|None) or statements
                while not self.is_op("}"):
                    if self.is_id("case"):
                        self.next()
                        e = self.expr()
                        self.expect(":")
                        body.append(("case", e))
                    elif self.is_id("default"):
                        self.next()
                        self.expect(":")
                        body.append(("case", None))
                    else:
                        body.append(self.stmt())
                self.expect("}")
                return ("switch", v, body)
            if kw in ("break", "continue"):
                self.next()
                self.expect(";")
                return (kw,)
            if kw == "return":
                self.next()
                e = None if self.is_op(";") else self.expr()
                self.expect(";")
                return ("return", e)
            if kw == "wait":
                self.next()
                e = self.expr()
                self.expect(";")
                return ("wait", e)
            if kw == "waittillframeend":
                self.next()
                self.expect(";")
                return ("wait", ("const", 0))
        s = self.simple()
        self.expect(";")
        return s

    def simple(self):
        e = self.expr()
        tok = self.peek()
        if tok[0] == "op":
            if tok[1] == "=":
                self.next()
                return ("assign", e, self.expr())
            if tok[1] in ("+=", "-=", "*=", "/=", "%=", "|=", "&=", "^="):
                self.next()
                return ("assign", e, ("bin", tok[1][0], e, self.expr()))
            if tok[1] in ("++", "--"):
                self.next()
                return ("assign", e, ("bin", tok[1][0], e, ("const", 1)))
        return ("expr", e)

    # -------------------------------------------------------------- expressions
    def expr(self, minprec=1):
        left = self.unary()
        while True:
            tok = self.peek()
            if tok[0] != "op" or tok[1] not in _BINPREC or _BINPREC[tok[1]] < minprec:
                return left
            op = tok[1]
            self.next()
            right = self.expr(_BINPREC[op] + 1)
            left = ("bin", op, left, right)

    def unary(self):
        if self.is_op("!"):
            self.next()
            return ("not", self.unary())
        if self.is_op("-"):
            self.next()
            return ("neg", self.unary())
        if self.is_op("~"):
            self.next()
            return ("bnot", self.unary())
        return self.postfix(self.primary())

    def args(self):
        self.expect("(")
        out = []
        while not self.is_op(")"):
            out.append(self.expr())
            if self.is_op(","):
                self.next()
        self.expect(")")
        return out

    def call_tail(self, obj, thread):
        """After an object (or none): [thread] name(args) | [thread] [[ptr]](args) | path::name(args)."""
        if self.is_op("[") and self.is_op("[", 1):
            self.next()
            self.next()
            ptr = self.expr()
            self.expect("]")
            self.expect("]")
            return ("call", ("ptr", ptr), self.args(), obj, thread)
        name = self.ident()
        if self.is_op("\\") or self.is_op("::"):
            while self.is_op("\\"):
                self.next()
                self.ident()
            self.expect("::")
            name = self.ident()
        return ("call", name.lower(), self.args(), obj, thread)

    def _starts_call(self, k=0):
        tok = self.peek(k)
        if tok[0] == "id":
            low = tok[1].lower()
            if low in ("thread", "childthread"):
                return True
            if low in _KEYWORDS:
                return False
            nxt = self.peek(k + 1)
            return nxt[0] == "op" and nxt[1] in ("(", "\\", "::")
        return tok[0] == "op" and tok[1] == "[" and self.peek(k + 1) == ("op", "[")

    def postfix(self, e):
        while True:
            if self.is_op("."):
                self.next()
                e = ("field", e, self.ident().lower())
            elif self.is_op("[") and not self.is_op("[", 1):
                self.next()
                idx = self.expr()
                self.expect("]")
                e = ("index", e, idx)
            elif self._starts_call():
                thread = False
                if self.is_id("thread") or self.is_id("childthread"):
                    self.next()
                    thread = True
                e = self.call_tail(e, thread)
            else:
                return e

    def primary(self):
        tok = self.next()
        kind, v = tok
        if kind == "num":
            return ("const", v)
        if kind == "str":
            return ("const", v)
        if kind == "op":
            if v == "(":
                a = self.expr()
                if self.is_op(","):
                    self.next()
                    b = self.expr()
                    self.expect(",")
                    c = self.expr()
                    self.expect(")")
                    return ("vec", a, b, c)
                self.expect(")")
                return a
            if v == "[":
                if self.is_op("]"):
                    self.next()
                    return ("newarray",)
                if self.is_op("["):
                    self.i -= 1
                    return self.call_tail(None, False)
            if v == "::":
                return ("funcref", self.ident().lower())
            raise GscError(f"unexpected {v!r} (token {self.i})")
        if kind == "id":
            low = v.lower()
            if low in ("thread", "childthread"):
                return self.call_tail(None, True)
            if low == "undefined":
                return ("const", None)
            if low == "true":
                return ("const", 1)
            if low == "false":
                return ("const", 0)
            if self.is_op("(") or self.is_op("\\") or self.is_op("::"):
                self.i -= 1
                return self.call_tail(None, False)
            if low in ("self", "level", "game", "anim"):
                return (low,)
            return ("var", low)
        raise GscError("unexpected end of script")


def parse(src):
    return Parser(tokenize(src)).parse_file()


# ---------------------------------------------------------------------------------------------------- values
class Arr:
    __slots__ = ("d",)

    def __init__(self):
        self.d = {}


class Ent:
    _next = 1

    def __init__(self, kind="struct"):
        self.kind = kind
        self.f = {}
        self.id = Ent._next
        Ent._next += 1

    def __repr__(self):
        return f"<{self.kind} {self.id}>"


class HudElem(Ent):
    def __init__(self, owner=None):
        super().__init__("hudelem")
        self.owner = owner
        self.destroyed = False
        self.f.update({"x": 0, "y": 0, "alignx": "left", "aligny": "top", "horzalign": "left", "vertalign": "top",
                       "alpha": 1, "color": (1.0, 1.0, 1.0), "fontscale": 1, "font": "default", "sort": 0})
        self.text = None
        self.shader = None
        self.width = self.height = 0
        self.elemtype = None


class FuncRef:
    __slots__ = ("name",)

    def __init__(self, name):
        self.name = name


class _Break(Exception):
    pass


class _Continue(Exception):
    pass


class _Return(Exception):
    def __init__(self, v):
        self.v = v


class _Killed(Exception):
    pass


class Thread:
    def __init__(self, vm, gen, name):
        self.vm = vm
        self.gen = gen
        self.name = name
        self.endons = set()           # (ent id, event)
        self.wake = 0.0
        self.waiting = None           # (ent id, event)
        self.result = None
        self.dead = False


def _num(v):
    if isinstance(v, bool):
        return int(v)
    if v is None:
        return 0
    if isinstance(v, str):
        try:
            return float(v) if "." in v else int(v)
        except ValueError:
            return 0
    return v


def _tostr(v):
    if v is None:
        return ""
    if isinstance(v, float):
        if v == int(v) and abs(v) < 1e15:
            return str(int(v))
        return ("%g" % v)
    if isinstance(v, tuple):
        return "(" + ", ".join(_tostr(x) for x in v) + ")"
    return str(v)


def _truth(v):
    if v is None:
        return False
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v != ""
    return True


# ---------------------------------------------------------------------------------------------------- VM
class GscVM:
    """One script VM. `files` maps script name -> parsed functions; calls resolve across all loaded files."""

    MIN_WAIT = 0.05

    def __init__(self, session, buttons=None, player_name="GugaView", dvars=None):
        self.s = session
        self.funcs = {}
        self.threads = []
        self.time = 0.0
        self.level = Ent("level")
        self.game = Ent("game")
        self.anim = Ent("anim")
        self.players = []
        self.huds = []
        self.dvars = dict(dvars or {})
        self.buttons = buttons or {}
        self.player_name = player_name
        self.cur = None
        self.missing = set()
        self.rng = random.Random(1234)
        self.level.f["players"] = Arr()
        self.level.f["uiparent"] = Ent("uiparent")
        self.pad_state = set()

    def log(self, text):
        self.s.log_line("gsc: " + text)

    # -------------------------------------------------------------- loading / threads
    def load(self, name, src):
        funcs = parse(src)
        self.funcs.update(funcs)
        self.log(f"loaded {name} ({len(funcs)} functions)")
        return funcs

    def spawn(self, fname, self_ent, args=(), name=None):
        if fname not in self.funcs:
            self.log(f"function {fname} not found")
            return None
        t = Thread(self, None, name or fname)
        t.gen = self._run_thread(t, fname, self_ent, list(args))
        t.wake = self.time
        self.threads.append(t)
        self._step(t)
        return t

    def _run_thread(self, t, fname, self_ent, args):
        try:
            yield from self.call_func(fname, self_ent, args)
        except _Killed:
            pass

    def _step(self, t, value=None):
        prev = self.cur
        self.cur = t
        try:
            req = t.gen.send(value) if t.gen.gi_frame is not None and t.gen.gi_running is False and \
                t.gen.gi_frame.f_lasti >= 0 else next(t.gen)
        except StopIteration:
            t.dead = True
            req = None
        except GscError as e:
            t.dead = True
            self.log(f"thread {t.name}: {e}")
            req = None
        finally:
            self.cur = prev
        if t.dead or req is None:
            t.dead = True
            return
        if req[0] == "wait":
            t.wake = self.time + max(self.MIN_WAIT if req[1] > 0 else 0.0, req[1])
            if req[1] <= 0:
                t.wake = self.time + 1e-6
        elif req[0] == "waittill":
            t.waiting = (req[1], req[2])

    def tick(self, now):
        """Run every thread that is due up to game time `now`."""
        self.time = max(self.time, now)
        for _pass in range(64):
            ran = False
            for t in list(self.threads):
                if t.dead or t.waiting is not None or t.wake > self.time:
                    continue
                ran = True
                v, t.result = t.result, None
                self._step(t, v)
            self.threads = [t for t in self.threads if not t.dead]
            if not ran:
                break

    def notify(self, ent, event, args=()):
        key = (ent.id, event)
        for t in self.threads:
            if t.dead:
                continue
            if key in t.endons:
                t.dead = True
                if t is not self.cur:
                    t.gen.close()
                continue
            if t.waiting == key:
                t.waiting = None
                t.result = list(args)
                t.wake = self.time
        if self.cur is not None and self.cur.dead:
            raise _Killed()

    # -------------------------------------------------------------- execution
    def call_func(self, fname, self_ent, args):
        params, body = self.funcs[fname]
        local = {"self": self_ent}
        for i, p in enumerate(params):
            local[p] = args[i] if i < len(args) else None
        try:
            yield from self.exec(body, local)
        except _Return as r:
            return r.v
        return None

    def exec(self, st, L):
        k = st[0]
        if k == "block":
            for s in st[1]:
                yield from self.exec(s, L)
        elif k == "expr":
            yield from self.eval(st[1], L)
        elif k == "assign":
            v = yield from self.eval(st[2], L)
            yield from self.store(st[1], v, L)
        elif k == "if":
            c = yield from self.eval(st[1], L)
            if _truth(c):
                yield from self.exec(st[2], L)
            elif st[3] is not None:
                yield from self.exec(st[3], L)
        elif k == "for":
            _, init, cond, post, body = st
            if init is not None:
                yield from self.exec(init, L)
            guard = 0
            while True:
                if cond is not None:
                    c = yield from self.eval(cond, L)
                    if not _truth(c):
                        break
                try:
                    yield from self.exec(body, L)
                except _Break:
                    break
                except _Continue:
                    pass
                if post is not None:
                    yield from self.exec(post, L)
                guard += 1
                if guard > 100000:
                    raise GscError("infinite loop without wait")
        elif k == "foreach":
            arr = yield from self.eval(st[2], L)
            vals = list(arr.d.values()) if isinstance(arr, Arr) else []
            for v in vals:
                L[st[1]] = v
                try:
                    yield from self.exec(st[3], L)
                except _Break:
                    break
                except _Continue:
                    pass
        elif k == "switch":
            v = yield from self.eval(st[1], L)
            body = st[2]
            start = None
            default = None
            for i, s in enumerate(body):
                if s[0] == "case":
                    if s[1] is None:
                        default = i
                        continue
                    cv = yield from self.eval(s[1], L)
                    if cv == v and type(cv) is type(v) or (isinstance(cv, (int, float)) and
                                                             isinstance(v, (int, float)) and cv == v):
                        start = i
                        break
            if start is None:
                start = default
            if start is not None:
                try:
                    for s in body[start:]:
                        if s[0] == "case":
                            continue
                        yield from self.exec(s, L)
                except _Break:
                    pass
        elif k == "break":
            raise _Break()
        elif k == "continue":
            raise _Continue()
        elif k == "return":
            v = None
            if st[1] is not None:
                v = yield from self.eval(st[1], L)
            raise _Return(v)
        elif k == "wait":
            v = yield from self.eval(st[1], L)
            yield ("wait", float(_num(v)))
        else:
            raise GscError(f"bad statement {k}")

    def store(self, target, v, L):
        k = target[0]
        if k == "var":
            L[target[1]] = v
        elif k == "field":
            obj = yield from self.eval(target[1], L)
            if isinstance(obj, Ent):
                if v is None:
                    obj.f.pop(target[2], None)
                else:
                    obj.f[target[2]] = v
        elif k == "index":
            obj = yield from self.eval(target[1], L)
            if obj is None:                 # auto-create arrays on first store (a[x] = v with a undefined)
                obj = Arr()
                yield from self.store(target[1], obj, L)
            idx = yield from self.eval(target[2], L)
            if isinstance(obj, Arr):
                if isinstance(idx, float) and idx == int(idx):
                    idx = int(idx)
                if v is None:
                    obj.d.pop(idx, None)
                else:
                    obj.d[idx] = v
        else:
            raise GscError(f"cannot assign to {k}")

    def eval(self, e, L):
        k = e[0]
        if k == "const":
            return e[1]
        if k == "var":
            return L.get(e[1])
        if k == "self":
            return L.get("self")
        if k == "level":
            return self.level
        if k == "game":
            return self.game
        if k == "anim":
            return self.anim
        if k == "field":
            obj = yield from self.eval(e[1], L)
            return self.get_field(obj, e[2])
        if k == "index":
            obj = yield from self.eval(e[1], L)
            idx = yield from self.eval(e[2], L)
            if isinstance(obj, Arr):
                if isinstance(idx, float) and idx == int(idx):
                    idx = int(idx)
                return obj.d.get(idx)
            if isinstance(obj, str) and isinstance(idx, int) and 0 <= idx < len(obj):
                return obj[idx]
            if isinstance(obj, tuple) and isinstance(idx, int) and 0 <= idx < len(obj):
                return obj[idx]
            return None
        if k == "bin":
            op = e[1]
            if op == "&&":
                a = yield from self.eval(e[2], L)
                if not _truth(a):
                    return 0
                b = yield from self.eval(e[3], L)
                return 1 if _truth(b) else 0
            if op == "||":
                a = yield from self.eval(e[2], L)
                if _truth(a):
                    return 1
                b = yield from self.eval(e[3], L)
                return 1 if _truth(b) else 0
            a = yield from self.eval(e[2], L)
            b = yield from self.eval(e[3], L)
            return self.binop(op, a, b)
        if k == "not":
            v = yield from self.eval(e[1], L)
            return 0 if _truth(v) else 1
        if k == "neg":
            v = yield from self.eval(e[1], L)
            if isinstance(v, tuple):
                return tuple(-x for x in v)
            return -_num(v)
        if k == "bnot":
            v = yield from self.eval(e[1], L)
            return ~int(_num(v))
        if k == "vec":
            a = yield from self.eval(e[1], L)
            b = yield from self.eval(e[2], L)
            c = yield from self.eval(e[3], L)
            return (float(_num(a)), float(_num(b)), float(_num(c)))
        if k == "newarray":
            return Arr()
        if k == "funcref":
            return FuncRef(e[1])
        if k == "call":
            return (yield from self.call(e, L))
        raise GscError(f"bad expression {k}")

    def get_field(self, obj, name):
        if isinstance(obj, Arr):
            return len(obj.d) if name == "size" else None
        if isinstance(obj, str):
            return len(obj) if name == "size" else None
        if isinstance(obj, tuple):
            return {"x": obj[0], "y": obj[1], "z": obj[2]}.get(name) if len(obj) == 3 else None
        if isinstance(obj, Ent):
            if obj is self.level and name == "players":
                arr = Arr()
                for i, p in enumerate(self.players):
                    arr.d[i] = p
                return arr
            return obj.f.get(name)
        return None

    def binop(self, op, a, b):
        if op == "==":
            return 1 if self._eq(a, b) else 0
        if op == "!=":
            return 0 if self._eq(a, b) else 1
        if op == "+" and (isinstance(a, str) or isinstance(b, str)):
            return _tostr(a) + _tostr(b)
        if isinstance(a, tuple) or isinstance(b, tuple):
            if op in "+-":
                av = a if isinstance(a, tuple) else (a,) * 3
                bv = b if isinstance(b, tuple) else (b,) * 3
                return tuple(x + y if op == "+" else x - y for x, y in zip(av, bv))
            if op in "*/":
                if isinstance(a, tuple) and not isinstance(b, tuple):
                    return tuple(x * b if op == "*" else x / (b or 1) for x in a)
                if isinstance(b, tuple) and not isinstance(a, tuple) and op == "*":
                    return tuple(a * x for x in b)
            return None
        a, b = _num(a), _num(b)
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "/":
            if b == 0:
                raise GscError("divide by zero")
            if isinstance(a, int) and isinstance(b, int) and a % b == 0:
                return a // b
            return a / b
        if op == "%":
            if b == 0:
                raise GscError("divide by zero")
            return int(a) % int(b)
        if op == "<":
            return 1 if a < b else 0
        if op == ">":
            return 1 if a > b else 0
        if op == "<=":
            return 1 if a <= b else 0
        if op == ">=":
            return 1 if a >= b else 0
        if op == "&":
            return int(a) & int(b)
        if op == "|":
            return int(a) | int(b)
        if op == "^":
            return int(a) ^ int(b)
        if op == "<<":
            return int(a) << int(b)
        if op == ">>":
            return int(a) >> int(b)
        raise GscError(f"bad operator {op}")

    @staticmethod
    def _eq(a, b):
        if a is None or b is None:
            return a is None and b is None
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return a == b
        if type(a) is not type(b):
            return False
        if isinstance(a, (Ent, Arr)):
            return a is b
        if isinstance(a, FuncRef):
            return a.name == b.name
        return a == b

    # -------------------------------------------------------------- calls
    def call(self, e, L):
        _, fn, arg_nodes, obj_node, thread = e
        obj = L.get("self")
        has_obj = obj_node is not None
        if has_obj:
            obj = yield from self.eval(obj_node, L)
        if isinstance(fn, tuple):            # [[ptr]](...)
            ref = yield from self.eval(fn[1], L)
            fname = ref.name if isinstance(ref, FuncRef) else None
            if fname is None:
                return None
        else:
            fname = fn
        if fname == "waittill":
            ev = yield from self.eval(arg_nodes[0], L)
            ent = obj if isinstance(obj, Ent) else self.level
            res = yield ("waittill", ent.id, ev)
            for i, node in enumerate(arg_nodes[1:]):
                if node[0] == "var":
                    L[node[1]] = res[i] if res and i < len(res) else None
            return None
        args = []
        for a in arg_nodes:
            v = yield from self.eval(a, L)
            args.append(v)
        if fname in self.funcs:
            if thread:
                self.spawn(fname, obj, args)
                return None
            return (yield from self.call_func(fname, obj, args))
        b = getattr(self, "b_" + fname, None)
        if b is None:
            if fname not in self.missing:
                self.missing.add(fname)
                self.log(f"builtin {fname} not emulated (undefined)")
            return None
        r = b(obj if has_obj or True else None, args)
        if hasattr(r, "send"):               # generator builtins (they may wait)
            r = yield from r
        return r

    # -------------------------------------------------------------- builtins (functions and methods)
    def b_endon(self, ent, a):
        if self.cur is not None and isinstance(ent, Ent):
            self.cur.endons.add((ent.id, a[0]))

    def b_notify(self, ent, a):
        if isinstance(ent, Ent):
            self.notify(ent, a[0], a[1:])

    def b_isdefined(self, _o, a):
        return 1 if a and a[0] is not None else 0

    def b_isstring(self, _o, a):
        return 1 if a and isinstance(a[0], str) else 0

    def b_isarray(self, _o, a):
        return 1 if a and isinstance(a[0], Arr) else 0

    def b_int(self, _o, a):
        v = a[0] if a else 0
        try:
            return int(float(v)) if isinstance(v, str) else int(_num(v))
        except ValueError:
            return 0

    def b_float(self, _o, a):
        return float(_num(a[0])) if a else 0.0

    def b_strtok(self, _o, a):
        arr = Arr()
        seps = a[1] or ""
        parts = re.split("[" + re.escape(seps) + "]", a[0] or "") if seps else [a[0]]
        for p in parts:
            if p:
                arr.d[len(arr.d)] = p
        return arr

    def b_getsubstr(self, _o, a):
        s = a[0] or ""
        start = int(_num(a[1]))
        end = int(_num(a[2])) if len(a) > 2 and a[2] is not None else len(s)
        return s[start:end]

    def b_issubstr(self, _o, a):
        return 1 if (a[1] or "") in (a[0] or "") else 0

    def b_tolower(self, _o, a):
        return (a[0] or "").lower()

    def b_getarraykeys(self, _o, a):
        arr = Arr()
        if isinstance(a[0], Arr):
            for key in reversed(list(a[0].d)):
                arr.d[len(arr.d)] = key
        return arr

    def b_spawnstruct(self, _o, _a):
        return Ent("struct")

    def b_getdvar(self, _o, a):
        v = self.dvars.get((a[0] or "").lower(), "")
        return _tostr(v)

    def b_getdvarint(self, _o, a):
        return int(_num(self.dvars.get((a[0] or "").lower(), 0)))

    def b_getdvarfloat(self, _o, a):
        return float(_num(self.dvars.get((a[0] or "").lower(), 0)))

    def b_setdvar(self, _o, a):
        self.dvars[(a[0] or "").lower()] = a[1] if len(a) > 1 else ""
        self.log(f"setdvar {a[0]} {_tostr(a[1]) if len(a) > 1 else ''}")

    def b_setclientdvar(self, _o, a):
        self.log(f"setclientdvar {a[0]} {_tostr(a[1]) if len(a) > 1 else ''}")

    def b_randomint(self, _o, a):
        return self.rng.randrange(max(1, int(_num(a[0]))))

    def b_randomintrange(self, _o, a):
        lo, hi = int(_num(a[0])), int(_num(a[1]))
        return self.rng.randrange(lo, hi) if hi > lo else lo

    def b_randomfloatrange(self, _o, a):
        return self.rng.uniform(float(_num(a[0])), float(_num(a[1])))

    def b_abs(self, _o, a):
        return abs(_num(a[0]))

    def b_gettime(self, _o, _a):
        return int(self.time * 1000)

    def b_iprintln(self, _o, a):
        self.s.notify("iprintln", _tostr(a[0]) if a else "")

    b_iprintlnbold = b_iprintln

    def b_ishost(self, ent, _a):
        return 1 if isinstance(ent, Ent) and ent.f.get("__host") else 0

    def b_isalive(self, ent, _a):
        return 1 if isinstance(ent, Ent) and ent.kind == "player" else 0

    def b_getentitynumber(self, ent, _a):
        return self.players.index(ent) if ent in self.players else 0

    def b_freezecontrols(self, _o, _a):
        return None

    def _noop(self, _o, _a):
        return None

    b_precacheshader = b_precachemodel = b_precachestring = b_precacheitem = _noop

    def b_loadfx(self, _o, a):
        return a[0] if a else None

    # buttons
    def _btn(self, name):
        return 1 if name in self.pad_state else 0

    def b_adsbuttonpressed(self, _o, _a):
        return self._btn("ads")

    def b_attackbuttonpressed(self, _o, _a):
        return self._btn("attack")

    def b_meleebuttonpressed(self, _o, _a):
        return self._btn("melee")

    def b_usebuttonpressed(self, _o, _a):
        return self._btn("use")

    def b_fragbuttonpressed(self, _o, _a):
        return self._btn("frag")

    def b_secondaryoffhandbuttonpressed(self, _o, _a):
        return self._btn("smoke")

    def b_jumpbuttonpressed(self, _o, _a):
        return self._btn("jump")

    def b_actionslotonebuttonpressed(self, _o, _a):
        return self._btn("dpad_up")

    def b_actionslottwobuttonpressed(self, _o, _a):
        return self._btn("dpad_down")

    def b_actionslotthreebuttonpressed(self, _o, _a):
        return self._btn("dpad_left")

    def b_actionslotfourbuttonpressed(self, _o, _a):
        return self._btn("dpad_right")

    # HUD (game builtins + the native _hud_util helpers)
    def _new_hud(self, owner):
        h = HudElem(owner)
        self.huds.append(h)
        return h

    def b_newhudelem(self, _o, _a):
        return self._new_hud(None)

    def b_newclienthudelem(self, _o, a):
        return self._new_hud(a[0] if a else None)

    def b_createfontstring(self, ent, a):
        h = self._new_hud(ent if isinstance(ent, Ent) and ent.kind == "player" else None)
        h.elemtype = "font"
        h.f["font"] = a[0] if a else "default"
        h.f["fontscale"] = _num(a[1]) if len(a) > 1 and a[1] is not None else 1
        h.f["baseFontScale".lower()] = h.f["fontscale"]
        h.f["parent"] = self.level.f["uiparent"]
        return h

    def b_createserverfontstring(self, _o, a):
        return self.b_createfontstring(None, a)

    def b_createicon(self, ent, a):
        h = self._new_hud(ent if isinstance(ent, Ent) and ent.kind == "player" else None)
        h.elemtype = "icon"
        h.shader = a[0] if a else "white"
        h.width = _num(a[1]) if len(a) > 1 and a[1] is not None else 0
        h.height = _num(a[2]) if len(a) > 2 and a[2] is not None else 0
        h.f["width"], h.f["height"] = h.width, h.height
        h.f["parent"] = self.level.f["uiparent"]
        return h

    def b_createservericon(self, _o, a):
        return self.b_createicon(None, a)

    def b_setshader(self, h, a):
        if isinstance(h, HudElem):
            h.shader = a[0] if a else None
            if len(a) > 2:
                h.width, h.height = _num(a[1]), _num(a[2])
                h.f["width"], h.f["height"] = h.width, h.height

    def b_setpoint(self, h, a):
        if not isinstance(h, HudElem):
            return
        point = (a[0] or "CENTER").upper() if a else "CENTER"
        rel = (a[1] or point).upper() if len(a) > 1 and a[1] is not None else point
        h.f["alignx"] = "left" if "LEFT" in point else "right" if "RIGHT" in point else "center"
        h.f["aligny"] = "top" if "TOP" in point else "bottom" if "BOTTOM" in point else "middle"
        h.f["horzalign"] = ("left" if "LEFT" in rel else "right" if "RIGHT" in rel else "center") + "_adjustable"
        h.f["vertalign"] = ("top" if "TOP" in rel else "bottom" if "BOTTOM" in rel else "middle") + "_adjustable"
        h.f["x"] = _num(a[2]) if len(a) > 2 and a[2] is not None else 0
        h.f["y"] = _num(a[3]) if len(a) > 3 and a[3] is not None else 0
        h.f["point"], h.f["relativepoint"] = point, rel

    def b_settext(self, h, a):
        if isinstance(h, HudElem):
            h.text = a[0] if a else None

    def b_setvalue(self, h, a):
        if isinstance(h, HudElem):
            h.text = _tostr(a[0]) if a else None

    def b_destroy(self, h, _a):
        if isinstance(h, HudElem):
            h.destroyed = True
            if h in self.huds:
                self.huds.remove(h)

    b_fadeovertime = b_moveovertime = b_scaleovertime = b_changefontscaleovertime = _noop

    def b_clearalltextafterhudelem(self, _o, _a):
        return None

    # -------------------------------------------------------------- the match
    def connect_player(self, name, host=True):
        p = Ent("player")
        p.f["name"] = name
        p.f["__host"] = 1 if host else 0
        p.f["team"] = "allies"
        p.f["health"] = 100
        p.f["origin"] = (0.0, 0.0, 0.0)
        p.f["angles"] = (0.0, 0.0, 0.0)
        self.players.append(p)
        self.notify(self.level, "connected", [p])
        self.notify(self.level, "connecting", [p])
        return p

    # -------------------------------------------------------------- drawing
    def draws(self, screen):
        """HUD elements -> DrawCmds (virtual 640x480, scaled to the screen height)."""
        w, h = screen
        sc = h / 480.0
        out = []
        for i, e in sorted(enumerate(self.huds), key=lambda p: (_num(p[1].f.get("sort", 0)), p[0])):
            if e.destroyed:
                continue
            alpha = float(_num(e.f.get("alpha", 1)))
            if alpha <= 0:
                continue
            col = e.f.get("color") or (1.0, 1.0, 1.0)
            if not isinstance(col, tuple):
                col = (1.0, 1.0, 1.0)
            color = (float(col[0]), float(col[1]), float(col[2]), alpha)
            ha = str(e.f.get("horzalign", "left")).replace("_adjustable", "")
            va = str(e.f.get("vertalign", "top")).replace("_adjustable", "")
            x, y = float(_num(e.f.get("x", 0))), float(_num(e.f.get("y", 0)))
            if ha == "fullscreen":
                bx, xs = 0.0, w / 640.0
            else:
                bx, xs = {"left": 0.0, "center": w / 2.0, "right": float(w)}.get(ha, 0.0), sc
            by = {"top": 0.0, "middle": h / 2.0, "center": h / 2.0, "bottom": float(h)}.get(va, 0.0)
            ys = h / 480.0
            px, py = bx + x * xs, by + y * ys
            ax, ay = e.f.get("alignx", "left"), e.f.get("aligny", "top")
            if e.elemtype == "icon" or (e.shader and e.text is None):
                ww, hh = float(_num(e.width)) * xs, float(_num(e.height)) * ys
                if ax == "center":
                    px -= ww / 2
                elif ax == "right":
                    px -= ww
                if ay in ("middle", "center"):
                    py -= hh / 2
                elif ay == "bottom":
                    py -= hh
                mat = e.shader or "white"
                out.append(DrawCmd("rect" if mat in ("white", "$white") else "pic", px, py, ww, hh, color=color,
                                   material=mat))
                continue
            text = e.text if isinstance(e.text, str) else (e.f.get("label") if isinstance(e.f.get("label"), str)
                                                          else None)
            if not text:
                continue
            from .bo2_119 import text_width
            size = 11.0 * float(_num(e.f.get("fontscale", 1))) * ys
            tw = text_width(text, size)
            if ax == "center":
                px -= tw / 2
            elif ax == "right":
                px -= tw
            if ay == "top":
                py += size
            elif ay in ("middle", "center"):
                py += size / 2
            out.append(DrawCmd("text", px, py, text=text, font=str(e.f.get("font", "default")), font_px=size,
                               scale_x=1.0, scale_y=1.0, color=color))
        return out
