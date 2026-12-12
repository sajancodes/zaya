from core.gesture.gesture_engine import GestureEngine
from test_virtual_keyboard import hand


def test_pose_needs_stability_and_loss_clears_state():
    engine=GestureEngine()
    assert engine.update((hand(1),),1)==[]
    assert engine.update((hand(1.05),),1.05)==[]
    events=engine.update((hand(1.15),),1.15)
    assert events[0].type=='INDEX_ONLY' and events[0].metadata['phase']=='enter'
    engine.update((),1.2)
    assert engine.update((hand(1.3),),1.3)==[]


def test_two_hand_spread_needs_its_own_stability_period():
    from dataclasses import replace
    from core.gesture.hand_model import Point
    engine=GestureEngine();events=[]
    for t,distance in ((1.,.3),(1.15,.3),(1.2,.5),(1.25,.5),(1.35,.5)):
        left=replace(hand(t,index=False),hand_id='Left',palm_center=Point(.2,.5,0))
        right=replace(hand(t,index=False),palm_center=Point(.2+distance,.5,0))
        batch=engine.update((left,right),t)
        if t<1.35:assert not any(e.type=='TWO_HAND_SPREAD' for e in batch)
        events+=batch
    assert len([e for e in events if e.type=='TWO_HAND_SPREAD' and e.metadata['phase']=='enter'])==1


def _activate_spread():
    from dataclasses import replace
    from core.gesture.hand_model import Point
    engine=GestureEngine()
    for t,distance in ((1.,.3),(1.15,.3),(1.2,.5),(1.25,.5),(1.35,.5)):
        left=replace(hand(t,index=False),hand_id='Left',palm_center=Point(.2,.5,0))
        right=replace(hand(t,index=False),palm_center=Point(.2+distance,.5,0))
        engine.update((left,right),t)
    assert engine.two and engine.two['active']
    return engine


def test_two_hand_spread_emits_exit_on_hand_loss():
    from dataclasses import replace
    from core.gesture.hand_model import Point
    engine=_activate_spread()
    left=replace(hand(1.5,index=False),hand_id='Left',palm_center=Point(.2,.5,0))
    events=engine.update((left,),1.5)
    assert any(e.type=='TWO_HAND_SPREAD' and e.metadata['phase']=='exit' for e in events)


def test_two_hand_spread_emits_exit_on_confidence_drop():
    from dataclasses import replace
    from core.gesture.hand_model import Point
    engine=_activate_spread()
    left=replace(hand(1.5,index=False),hand_id='Left',palm_center=Point(.2,.5,0))
    right=replace(hand(1.5,index=False),palm_center=Point(.7,.5,0),confidence=0.5)
    events=engine.update((left,right),1.5)
    assert any(e.type=='TWO_HAND_SPREAD' and e.metadata['phase']=='exit' for e in events)
