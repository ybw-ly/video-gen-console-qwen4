# -*- coding: utf-8 -*-
import json, os, shutil, sys, time, urllib.request

OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
BASE = 'http://127.0.0.1:8795'
NAME = 'webtest-plan'


def get(u):
    with OP.open(BASE + u, timeout=20) as r:
        return json.load(r)


def post(u, obj):
    req = urllib.request.Request(BASE + u, json.dumps(obj, ensure_ascii=False).encode('utf-8'),
                                 {'Content-Type': 'application/json'})
    try:
        with OP.open(req, timeout=30) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode('utf-8', 'replace'))


def main():
    story = get('/api/story')['text']
    sc, r = post('/api/plan', {'name': NAME, 'story': story, 'seconds': 30, 'shots': 6,
                               'per_shot': 5, 'size': '864x480', 'steps': 4, 'cards': 1,
                               'xfade': 0.25, 'ref': 'ref01.png'})
    print('POST /api/plan', sc, r, flush=True)
    if sc != 200:
        return 1
    t0 = time.time()
    task = None
    while time.time() - t0 < 120:
        ts = get('/api/tasks')['tasks']
        task = next((x for x in ts if x['id'] == r['id']), None)
        if task and task['status'] not in ('queued', 'planning'):
            break
        time.sleep(3)
    print('elapsed', round(time.time() - t0, 1), 'status', (task or {}).get('status'),
          'stage', (task or {}).get('stage'), 'error', (task or {}).get('error'))
    if task:
        print('prompts', len(task.get('prompts') or []), 'timeline', task.get('timeline'))
        print('plan', task.get('saved_plan'))
        print('logs:'); [print(' ', x) for x in (task.get('logs_tail') or [])]
    ok = bool(task and task['status'] == 'plan_done' and len(task.get('prompts') or []) == 6
              and task.get('timeline', {}).get('total_frames') == 714)
    print('PLAN_API', 'PASS' if ok else 'FAIL')
    # cleanup test artifacts
    os.remove(r'<WORKSPACE>\agentworkplace3\video-console\plans\%s.json' % NAME) if os.path.isfile(r'<WORKSPACE>\agentworkplace3\video-console\plans\%s.json' % NAME) else None
    tf = r'<WORKSPACE>\agentworkplace3\qwen4-video\data\tasks.json'
    tasks = json.load(open(tf, encoding='utf-8'))
    tasks.pop(NAME, None)
    json.dump(tasks, open(tf, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    shutil.rmtree(r'<WORKSPACE>\agentworkplace3\qwen4-video\data\tasks\%s' % NAME, ignore_errors=True)
    print('cleanup done')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    sys.exit(main())
