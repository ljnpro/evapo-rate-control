"""All-pair source transaction; native writer/Stop ownership never migrates."""
from dataclasses import dataclass
from control_update import ControlUpdateError,migrate_controller


@dataclass(frozen=True)
class PairSourceStage:
    pair: object
    expected_control: object
    replacement: object
    owner: object = None
    facade_stage: object = None
    gate_stage: object = None


def unique_pairs(supervisor):
    result={}
    for retained in supervisor._device_states.values():
        for pair in retained:result[id(pair)]=pair
    for pair in supervisor.pairs:result[id(pair)]=pair
    return tuple(result.values())


def stage_all_sources(app,module,digest):
    """Detached staging only. A dirty brain is never cloned or queried."""
    stages=[];pairs=unique_pairs(app.supervisor)
    if any(key not in {id(pair) for pair in pairs} for key in app._native_engines):
        raise ControlUpdateError('Native source owner is not bound to a retained pair')
    for pair in pairs:
        control=pair.control
        if control is None:continue
        owner=app._native_engines.get(id(pair))
        if owner is None:
            if getattr(control,'native_managed_facade',False):
                raise ControlUpdateError('Managed facade has no native source owner')
            stages.append(PairSourceStage(pair,control,migrate_controller(control,module)))
            continue
        if owner.facade is not control:
            raise ControlUpdateError('Managed pair/facade ownership mismatch')
        prepared=control.prepare_source(module,digest)
        gate_stage=owner.gate.prepare_primary_source(module,prepared.port,
            recoverer=prepared.recoverer,health_probe=prepared.health_probe,source_sha256=digest)
        stages.append(PairSourceStage(pair,control,prepared.controller,owner,prepared,gate_stage))
    return tuple(stages)


def validate_all_sources(app,stages):
    for s in stages:
        if s.pair.control is not s.expected_control:
            raise ControlUpdateError('A pair source changed during preparation')
        if s.owner is not None:
            if app._native_engines.get(id(s.pair)) is not s.owner or s.owner.facade is not s.expected_control:
                raise ControlUpdateError('Native source owner changed during preparation')
            s.owner.gate.validate_prepared_source(s.gate_stage)
            if s.expected_control.validate_install(s.facade_stage) is False:
                raise ControlUpdateError('Facade actual journal/source changed during preparation')


def commit_all_sources(app,stages):
    """Called under shared write_gate + app.lock after every validation.

    Facade commit_source is an audited assignments-only operation. An unexpected
    commit exception is a native integrity fault, never a return to partial old
    brains or an automatic second ENABLE attempt.
    """
    receipts=[]
    try:
        for s in stages:
            if s.owner is None:s.pair.control=s.replacement
            else:
                s.expected_control.commit_source(s.facade_stage)
                receipts.append((s.pair.name,s.owner.gate.commit_prepared_source(s.gate_stage)))
    except BaseException:
        app.emergency.set()  # Latch before any further proposal can be admitted.
        app._native_ledger.mark_uncertain()
        raise
    return tuple(receipts)
