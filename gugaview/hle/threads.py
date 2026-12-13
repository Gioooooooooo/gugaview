"""Cooperative PPU threads with a virtual clock. Sleeping fast-forwards the clock, so long startup sleeps cost nothing."""
from dataclasses import dataclass, field


class Yield(Exception):
    """Raised by an HLE function to suspend the current thread. The thread resumes at LR with r3 = result."""

    def __init__(self, wake_us=None, result=0, block_on=None):
        super().__init__("yield")
        self.wake_us, self.result, self.block_on = wake_us, result, block_on


class ThreadExit(Exception):
    def __init__(self, code=0):
        super().__init__("thread exit")
        self.code = code


@dataclass
class Thread:
    tid: int
    name: str
    entry: int          # code address
    toc: int
    arg: int
    stack_top: int
    stack_size: int
    prio: int = 1000
    state: str = "ready"            # ready | sleeping | blocked | exited | faulted
    wake_us: int = 0
    regs: dict = field(default_factory=dict)
    started: bool = False
    exit_code: int = 0
    error: str = ""
    block_on: object = None
    steps: int = 0
    resume_pc: int = 0
    wakes: int = 0


GPR_SAVE = ("r", "f", "lr", "ctr", "cr", "xer", "v")


def save_regs(cpu):
    out = {}
    for k in GPR_SAVE:
        if hasattr(cpu, k):
            val = getattr(cpu, k)
            out[k] = [list(x) if isinstance(x, list) else x for x in val] if isinstance(val, list) else val
    return out


def load_regs(cpu, regs):
    for k, val in regs.items():
        if isinstance(val, list):
            setattr(cpu, k, [list(x) if isinstance(x, list) else x for x in val])
        else:
            setattr(cpu, k, val)
