from pathlib import Path
from unittest.mock import patch
import socket
import check_saved as evidence
from jev_d1_metrics import read_production_metrics_v1
from semantic_pallet_planner.jev_select import packaging_d1_production as production
from semantic_pallet_planner.jev_select.contracts import DecisionContext
from semantic_pallet_planner.jev_select.selector import parse_response

def denied(*args, **kwargs):
    raise AssertionError('network is disabled')

socket.socket.connect = denied
socket.socket.connect_ex = denied
snapshots = []
for slot in evidence.slots:
    path = evidence.batch/'slots'/slot
    request_root = path/'ledger/requests'
    ledger = evidence.read(request_root / f"{evidence.read(request_root/'head.json')['sequence']:06}.json")
    ep = evidence.read(path/'episode.json')
    timings = {p.stem: evidence.read(p) for p in (path/'ledger/timings').glob('*.json')}
    requests = ledger['payload']['requests']
    config = evidence.s['executions'][0]['config']
    for row in requests:
        ctx = DecisionContext.from_dict(evidence.read(path/'ledger/contexts'/f"{row['decision_id']}.json"))
        assert parse_response(ctx, row, config).data == row['selection']
    snapshots.append({'checkpoint': ep['checkpoint'], 'requests': requests, 'started': True,
                      'start': evidence.read(path/'start.json'), 'end': evidence.read(path/'end.json'),
                      'timings': timings})
with patch.object(production, 'read_production', return_value=(evidence.s, evidence.result, snapshots)):
    assert read_production_metrics_v1(evidence.batch) == evidence.metrics
print('16 responses parsed through repository selector; full metric projection equals archived metric object')
