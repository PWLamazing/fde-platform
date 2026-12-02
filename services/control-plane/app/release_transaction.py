"""Single host operator deployment transaction with fail-closed crash recovery."""
import json
import os
from pathlib import Path


class ReleaseFrozen(RuntimeError):
    pass


class ReleaseOutcomeUnknown(RuntimeError):
    """A timed-out mutating transport may still be running remotely."""


def run_release(directory, lock_path, *, authorize, activate, verify, rollback):
    """Callbacks are trusted host functions, never request-supplied commands.

    Unknown/in-progress records or orphaned locks require explicit reconciliation.
    A replay returns a terminal receipt and never repeats a switch or rollback.
    """
    directory=Path(directory);lock_path=Path(lock_path)
    state_path=directory/'transaction.json'
    def previous():
        if not state_path.exists():
            return None
        state=json.loads(state_path.read_text())
        if state['status'] in ('healthy','rolled-back'):
            return state
        raise ReleaseFrozen('Existing nonterminal release; reconcile before any mutation')
    existing = previous()
    if existing is not None:
        return existing
    lock_path.parent.mkdir(parents=True,exist_ok=True)
    try:
        fd=os.open(lock_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    except FileExistsError as exc:
        raise ReleaseFrozen('Environment locked; do not steal or auto-expire lock') from exc
    terminal=False
    started=False
    def write(state):
        temporary=directory/'transaction.next'
        with temporary.open('x',encoding='utf-8') as stream:
            json.dump(state,stream,sort_keys=True);stream.write('\n');stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,state_path)
        return state
    try:
        with os.fdopen(fd,'w') as stream:
            stream.write(str(directory));stream.flush();os.fsync(stream.fileno())
        existing = previous()
        if existing is not None:
            return existing
        authorize()
        started=True
        write({'status':'switching'})
        try:
            activate()
            result=verify()
            if result is not True:raise ReleaseFrozen('New service verification failed')
            state=write({'status':'healthy','switched':True,'rolled_back':False})
        except ReleaseOutcomeUnknown as exc:
            write({'status':'frozen','failure_class':type(exc).__name__,
                   'reason':'mutating transport result unknown; inspect before rollback/retry'})
            raise ReleaseFrozen('Mutation outcome unknown; environment lock retained') from exc
        except Exception as exc:
            write({'status':'rolling-back','failure_class':type(exc).__name__})
            try:
                restored=rollback()
                if restored is not True:raise ReleaseFrozen('Rollback result unknown')
                state=write({'status':'rolled-back','switched':True,'rolled_back':True,
                             'failure_class':type(exc).__name__})
            except Exception as rollback_error:
                write({'status':'frozen','failure_class':type(exc).__name__,
                       'rollback_failure_class':type(rollback_error).__name__})
                raise ReleaseFrozen('Release/rollback unknown; lock retained for human reconciliation') from rollback_error
        terminal=True
        return state
    finally:
        if terminal or not started:
            lock_path.unlink()
