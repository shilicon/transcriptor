"""Observe malformed time inputs using real API and temporary synthetic jobs."""
import hashlib
import json
import runpy
from pathlib import Path

root = Path(__file__).resolve().parents[3]
p = runpy.run_path(str(root / 'audit/2026-11-27/update_probes.py'))


def hashes(folder):
    return {str(f.relative_to(folder)): hashlib.sha256(f.read_bytes()).hexdigest()
            for f in folder.rglob('*') if f.is_file()}


results = []
for value in ['00:nan', '1:-90', '0:-inf', '00:inf', '00:30.5', '43200:01', '-1:30']:
    with p['isolated_jobs_dir']() as (_, jobs):
        p['save_job'](p['make_job']('synthetic'))
        with p['TestClient'](p['main'].app, base_url='http://127.0.0.1:8765') as client:
            headers={'X-Transcriptor-Token':p['main'].security.TOKEN}
            seed=client.put('/api/jobs/synthetic/chapters',headers=headers,
                            json={'chapters':[{'start':0,'title':'Original'}]})
            assert seed.status_code==200
            before=hashes(jobs/'synthetic')
            response=client.put('/api/jobs/synthetic/chapters',headers=headers,
                                json={'chapters':[{'start':0,'title':'Opening'},
                                                  {'start':value,'title':'Second'}]})
            detail=client.get('/api/jobs/synthetic',headers=headers)
            results.append({'input':value,'save_status':response.status_code,
                            'detail_status':detail.status_code,
                            'files_unchanged':before==hashes(jobs/'synthetic'),
                            'saved_last_start':detail.json()['chapters'][-1]['start']})
print(json.dumps(results,ensure_ascii=False,indent=2))
