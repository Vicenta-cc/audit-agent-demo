"""Synthetic local media workload; zero network, not production throughput."""
import json
from pathlib import Path
import resource
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'tests'))
from test_comment_media_concurrency import CONFIG, fixture_media, visual
from backend.audit_agent.comment_media_delivery import prepare
from backend.audit_agent.asset_utils import DownloadResult
from backend.audit_agent.config import settings


def run():
    settings.use_remote_vlm=False
    output=[]
    with TemporaryDirectory() as temp:
        root=Path(temp)
        for count,kind in [(0,'static'),(20,'static'),(20,'gif'),(100,'mixed'),(600,'mixed')]:
            scenario=root/f'{count}-{kind}';scenario.mkdir()
            static=fixture_media(scenario)
            animation=fixture_media(scenario,True)
            calls=0;completed=0;deferred=0;downloads=0
            started=perf_counter();cpu=resource.getrusage(resource.RUSAGE_SELF)
            def model_call():
                nonlocal calls
                calls+=1
            def download(url,target,**budget):
                nonlocal downloads
                downloads+=1
                data=b'fixed-local-source'
                budget['on_bytes'](len(data))
                target.write_bytes(data)
                return DownloadResult(target)
            for post in range((count+99)//100):
                n=min(100,count-post*100)
                comments=[dict(comment_id=f'c{i}',pictures=[f'https://fixture.invalid/{i}']) for i in range(n)]
                manifest=prepare(scenario/'crawler',dict(job_id='fixture',platform='dy',content_key=f'post{post}'),
                                 comments,CONFIG,owner_id='fixture',download=download,fence=lambda:None,
                                 route_available=True,task_root=scenario)
                for index,item in enumerate(manifest['resources']):
                    if item['status']!='completed':deferred+=1;continue
                    prepared=animation if kind=='gif' or (kind=='mixed' and index%2) else static
                    result=visual(prepared,model_call)
                    completed+=result['audit_status']=='completed'
            usage=resource.getrusage(resource.RUSAGE_SELF)
            output.append(dict(attachments=count,kind=kind,model_stub_calls=calls,download_stub_calls=downloads,
                completed=completed,deferred=deferred,elapsed_seconds=round(perf_counter()-started,6),
                cpu_seconds=round(usage.ru_utime+usage.ru_stime-cpu.ru_utime-cpu.ru_stime,6),
                process_maxrss_native_units=usage.ru_maxrss,disk_bytes=sum(p.stat().st_size for p in scenario.rglob('*') if p.is_file())))
    return dict(scope='synthetic local delivery plus fixed visual-client responses; prepared static/GIF reused; no real decoding per attachment, platform, accounts, scheduling, tokens or network latency',scenarios=output)

if __name__=='__main__':
    print(json.dumps(run(),indent=2))
