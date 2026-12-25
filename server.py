# -*- coding: utf-8 -*-
"""Qwen4 出片台 · 本机网页控制台（127.0.0.1:8795）

页面里完成：写剧情 / 选参考图 / 设分镜参数 / 只生成分镜 / 开始真实出片 / 任务列表与进度 / 成片播放。
后端串行：Qwen4(8118 · 6-16档 low.json · 512K 上下文/KV约4GB) 读图写计划 → 8790 校验保存 → 停 Qwen4 释放显存 → 8790+8188 真实 H3 首镜试片 → 续跑整片 → 成片返回。
"""
import base64
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 8795
BASE_VC = 'http://127.0.0.1:8790'
BASE_COMFY = 'http://127.0.0.1:8188'
Q4_STUDIO = r'<WORKSPACE>\brain\surveys\20261221-video-console-qwen4'
Q4_CHECK = os.path.join(Q4_STUDIO, 'check')
Q4_INPUT = os.path.join(Q4_STUDIO, 'input')
STORY_FILE = os.path.join(Q4_INPUT, 'story.txt')
PLANS_DIR = r'<WORKSPACE>\agentworkplace3\video-console\plans'
DATA_DIR = os.path.join(HERE, 'data')
TASKS_FILE = os.path.join(DATA_DIR, 'tasks.json')
CONFIG_FILE = os.path.join(DATA_DIR, 'config.json')
PY312 = r'<DRIVE>\Dev\Python\Python312\python.exe'
QWEN_ROOT = r'<DRIVE>\Qwen4-SC117'
NO_WINDOW = 0x08000000
IMG_EXTS = ('.png', '.jpg', '.jpeg', '.webp')
POLL_S = 1.5
FULL_POLL_MAXWAIT = 14400
TRIAL_POLL_MAXWAIT = 900

sys.path.insert(0, Q4_CHECK)
import qwen4_dispatch as qd  # noqa: E402

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
LOCK = threading.RLock()
TASKS = {}
ACTIVE = None
Q4_STOP = {
    8117: [PY312, os.path.join(QWEN_ROOT, 'control.py'), 'stop'],
    8118: [PY312, os.path.join(QWEN_ROOT, 'low.py'), 'stop'],
}
Q4_START = {
    8117: [PY312, os.path.join(QWEN_ROOT, 'control.py'), 'start'],
    8118: [PY312, os.path.join(QWEN_ROOT, 'low.py'), 'start'],
}


def now():
    return time.strftime('%Y-%m-%d %H:%M:%S')


def atomic_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def load_json(path, default=None):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def save_tasks_locked():
    atomic_json(TASKS_FILE, TASKS)


def get_config():
    c = load_json(CONFIG_FILE, {})
    if not isinstance(c, dict):
        c = {}
    return c


def set_config(**kw):
    c = get_config()
    c.update(kw)
    atomic_json(CONFIG_FILE, c)
    return c


def get_json(url, timeout=15):
    with OPENER.open(url, timeout=timeout) as r:
        return json.load(r)


def post_json(url, obj, timeout=60):
    req = urllib.request.Request(url, json.dumps(obj, ensure_ascii=False).encode('utf-8'),
                                 {'Content-Type': 'application/json'})
    try:
        with OPENER.open(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        raw = e.read().decode('utf-8', 'replace')
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {'error': raw[:800]}


def gpu_state():
    try:
        r = subprocess.run([r'C:\Windows\System32\nvidia-smi.exe',
                            '--query-gpu=memory.used,memory.free,utilization.gpu',
                            '--format=csv,noheader,nounits'],
                           capture_output=True, text=True, timeout=8,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        a = [x.strip() for x in (r.stdout or '').strip().splitlines()[0].split(',')]
        return {'used': int(a[0]), 'free': int(a[1]), 'util': int(a[2])}
    except Exception as e:
        return {'error': str(e)}


def qwen_health():
    for port in (8117, 8118):
        try:
            h = get_json('http://127.0.0.1:%d/health' % port, timeout=3)
            if isinstance(h, dict) and h.get('status') == 'ok':
                h = dict(h)
                h['port'] = port
                return h
        except Exception:
            pass
    return None


def compy_queue():
    try:
        q = get_json(BASE_COMFY + '/queue', timeout=5)
        return {'running': len(q.get('queue_running') or []), 'pending': len(q.get('queue_pending') or [])}
    except Exception as e:
        return {'error': str(e)}


def list_refs():
    out = []
    try:
        for n in sorted(os.listdir(Q4_INPUT)):
            if n.lower().endswith(IMG_EXTS) and os.path.isfile(os.path.join(Q4_INPUT, n)):
                p = os.path.join(Q4_INPUT, n)
                out.append({'name': n, 'size': os.path.getsize(p), 'mtime': int(os.path.getmtime(p))})
    except Exception:
        pass
    out.sort(key=lambda x: (x['name'] != 'ref01.png', x['name'].lower()))
    return out


def sanitize_name(s):
    s = re.sub(r'[^0-9A-Za-z_.-]+', '-', str(s or '')).strip('-._')
    return s


def _normalize_split_spec(raw):
    """入口即校验并规范化 split 规格（与 8790 引擎一致，避免后台任务启动后才失败）。"""
    if raw is None or raw is False:
        return None
    if raw is True:
        return {'mode': 'auto', 'max': 9}
    if not isinstance(raw, dict):
        raise ValueError('split 必须是对象/数组/字符串')
    mode = raw.get('mode')
    if mode is None:
        if 'grid' in raw:
            mode = 'grid'
        elif 'boxes' in raw:
            mode = 'boxes'
        else:
            raise ValueError('split 缺少 mode/grid/boxes')
    if mode == 'auto':
        out = {'mode': 'auto'}
    elif mode == 'grid':
        grid = raw.get('grid')
        if not (isinstance(grid, (list, tuple)) and len(grid) == 2
                and all(isinstance(x, int) and not isinstance(x, bool) for x in grid)):
            raise ValueError('split.grid 必须是 [列, 行] 两个正整数')
        cols, rows = grid
        if not (1 <= cols <= 9 and 1 <= rows <= 9 and cols * rows <= 9):
            raise ValueError('参考图网格拆分需每边 1~9 且总格数不超过 9')
        if cols == 1 and rows == 1:
            return None
        out = {'mode': 'grid', 'grid': [cols, rows]}
    elif mode == 'boxes':
        boxes = raw.get('boxes')
        if not isinstance(boxes, list) or not boxes or len(boxes) > 9:
            raise ValueError('split.boxes 必须是 1~9 个框的数组')
        nb = []
        for i, b in enumerate(boxes):
            if not isinstance(b, (list, tuple)) or len(b) != 4:
                raise ValueError('split.boxes[%d] 必须是 [x0,y0,x1,y1]' % i)
            try:
                vals = [float(x) for x in b]
            except Exception:
                raise ValueError('split.boxes[%d] 必须是数字' % i)
            if not all(math.isfinite(x) for x in vals):
                raise ValueError('split.boxes[%d] 含非有限数字' % i)
            x0, y0, x1, y1 = vals
            if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
                raise ValueError('split.boxes[%d] 越界或坐标非法' % i)
            if x1 - x0 < 0.01 or y1 - y0 < 0.01:
                raise ValueError('split.boxes[%d] 区域过小' % i)
            nb.append([round(x0, 6), round(y0, 6), round(x1, 6), round(y1, 6)])
        out = {'mode': 'boxes', 'boxes': nb}
    else:
        raise ValueError('split.mode 非法: %r' % (mode,))
    maxn = raw.get('max', 9)
    if isinstance(maxn, bool) or not isinstance(maxn, int) or not (1 <= maxn <= 9):
        raise ValueError('split.max 需为 1~9 的整数')
    out['max'] = maxn
    return out


def parse_split_param(raw):
    """把 UI/API 的参考图拆分参数规范成 8790 的 split 规格；None=不拆。"""
    if raw is None:
        return None
    if isinstance(raw, list):
        if not raw or len(raw) > 9:
            raise ValueError('split 数组需为 1~9 项')
        return [_normalize_split_spec(x) for x in raw]
    if isinstance(raw, dict):
        return _normalize_split_spec(raw)
    if isinstance(raw, bool):
        return {'mode': 'auto', 'max': 9} if raw else None
    s = str(raw).strip().lower()
    if not s or s in ('none', 'off', '0', 'false'):
        return None
    if s in ('auto', '1', 'on', 'true'):
        return {'mode': 'auto', 'max': 9}
    m = re.fullmatch(r'grid:(\d+)x(\d+)', s)
    if m:
        cols, rows = int(m.group(1)), int(m.group(2))
        if not (1 <= cols <= 9 and 1 <= rows <= 9 and cols * rows <= 9):
            raise ValueError('参考图网格拆分需每边 1~9 且总格数不超过 9')
        if cols == 1 and rows == 1:
            return None
        return {'mode': 'grid', 'grid': [cols, rows]}
    raise ValueError('split 参数非法: %r（支持 空/auto/grid:CxR/对象）' % (raw,))


def split_label(spec):
    if not spec:
        return '不拆分'
    if isinstance(spec, dict):
        if spec.get('mode') == 'auto':
            return '自动识别面板'
        if spec.get('mode') == 'grid':
            g = spec.get('grid') or [1, 1]
            return '网格 %sx%s' % (g[0], g[1])
        if spec.get('mode') == 'boxes':
            return '框选 %d 块' % len(spec.get('boxes') or [])
    return '自定义拆分'


def unique_name(base):
    base = sanitize_name(base) or ('qwen4-' + time.strftime('%m%d-%H%M%S'))
    name = base
    k = 2
    while name in TASKS or os.path.isfile(os.path.join(PLANS_DIR, name + '.json')):
        name = '%s-%d' % (base, k)
        k += 1
    return name


def append_log(task, msg):
    line = '%s %s' % (time.strftime('%H:%M:%S'), msg)
    with LOCK:
        logs = task.setdefault('logs', [])
        if not logs or logs[-1] != line:
            logs.append(line)
            task['logs'] = logs[-160:]
        task['updated'] = now()
        save_tasks_locked()


def set_stage(task, status, stage):
    with LOCK:
        task['status'] = status
        task['stage'] = stage
        task['updated'] = now()
        save_tasks_locked()


def release_comfy_cache(task):
    """Qwen4（8118 low.json：约 6GB 显存 + 约 4GB KV 上下文）需要空闲显存；若 8188 只是空闲缓存占用（队列空/8790 无活动任务），释放它。"""
    try:
        q = compy_queue()
        vc = get_json(BASE_VC + '/api/health', timeout=5)
        g = gpu_state()
        free = int(g.get('free', 0)) if 'free' in g else 0
        if q.get('running') == 0 and q.get('pending') == 0 and vc.get('current_job') is None and free < 12000:
            req = urllib.request.Request(BASE_COMFY + '/free',
                                         json.dumps({'unload_models': True, 'free_memory': True}).encode('utf-8'),
                                         {'Content-Type': 'application/json'})
            with OPENER.open(req, timeout=30) as r:
                r.read()
            append_log(task, '已释放 8188 空闲缓存（队列 0/0、无活动任务，原 GPU 空闲 %sMiB）' % free)
            time.sleep(2)
    except Exception as e:
        append_log(task, '释放 8188 空闲缓存跳过: %s' % e)


def ensure_qwen(task):
    h = qwen_health()
    if h:
        if not h.get('loaded'):
            g = gpu_state()
            if 'free' in g and int(g['free']) < 12000:
                release_comfy_cache(task)
        append_log(task, 'Qwen4 已在运行（%s / %s，loaded=%s）' % (h.get('port'), h.get('model'), h.get('loaded')))
        return 'http://127.0.0.1:%d/v1' % h['port'], h['port']
    release_comfy_cache(task)
    append_log(task, 'Qwen4 未运行，正在拉起 6-16 档（low.json / 8118 / 512K 上下文）...')
    try:
        subprocess.Popen(Q4_START[8118], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         cwd=QWEN_ROOT, creationflags=NO_WINDOW)
    except Exception as e:
        raise RuntimeError('启动 Qwen4 失败: %s' % e)
    t0 = time.time()
    while time.time() - t0 < 90:
        h = qwen_health()
        if h:
            append_log(task, 'Qwen4 已就绪：端口 %s，max_context=%s，images=%s' % (
                h.get('port'), h.get('max_context'), h.get('images')))
            return 'http://127.0.0.1:%d/v1' % h['port'], h['port']
        time.sleep(2)
    raise RuntimeError('Qwen4 启动超时（90s），请检查 <DRIVE>\\Qwen4-SC117\\low-server.log / low-engine.log')


def make_plan(task, params, name, task_dir):
    """Qwen4 读图写分镜 → 8790 校验/保存，返回 plan。"""
    ref_name = params.get('ref') or 'ref01.png'
    ref_path = os.path.join(Q4_INPUT, os.path.basename(ref_name))
    if not os.path.isfile(ref_path):
        raise RuntimeError('参考图不存在: %s' % ref_path)
    ep, port = ensure_qwen(task)
    with LOCK:
        task['qwen_port'] = port
    a = SimpleNamespace(topic=params['story'], seconds=float(params['seconds']),
                        shots=int(params['shots']), per_shot=float(params.get('per_shot', 5)),
                        size=params.get('size', '864x480'), steps=int(params.get('steps', 4)),
                        cards=int(params.get('cards', 1)), xfade=float(params.get('xfade', 0.25)),
                        name=name)
    prompt = qd.build_prompt(a, ref_path)
    os.makedirs(task_dir, exist_ok=True)
    with open(os.path.join(task_dir, 'plan-prompt.txt'), 'w', encoding='utf-8') as f:
        f.write(prompt)
    max_tokens = min(6500, max(2000, 400 + a.shots * 280))
    set_stage(task, 'planning', 'Qwen4 读参考图写分镜（%d 镜 × %gs）' % (a.shots, a.per_shot))
    append_log(task, '请求 Qwen4 读图写分镜（%d 镜，目标 %gs，max_tokens=%d）...' % (a.shots, a.seconds, max_tokens))
    try:
        obj, dt = qd.call_qwen(ep, ref_path, prompt, max_tokens, 480)
    except Exception as e:
        raise RuntimeError('Qwen4 调用失败: %s' % e)
    text = ((obj.get('choices') or [{}])[0].get('message') or {}).get('content') or ''
    atomic_json(os.path.join(task_dir, 'plan-response.json'),
                {'elapsed_s': dt, 'usage': obj.get('usage'), 'content': text})
    try:
        plan = qd.extract_json(text)
    except Exception as e:
        raise RuntimeError('Qwen4 输出不是合法 JSON: %s' % e)
    plan['name'] = name
    shots = plan.get('shots') or []
    if len(shots) != a.shots:
        raise RuntimeError('Qwen4 返回镜头数 %d != 请求 %d' % (len(shots), a.shots))
    for i, s in enumerate(shots, 1):
        s['id'] = 's%02d' % i
    plan.setdefault('characters', {}).setdefault('dancer', {})['refs'] = [ref_path.replace('\\', '/')]
    split_spec = params.get('split')
    if split_spec:
        plan['characters']['dancer']['split'] = split_spec
        append_log(task, '参考图拆分: %s' % split_label(split_spec))
    atomic_json(os.path.join(task_dir, 'plan.json'), plan)
    prompts = [{'id': s.get('id'), 'prompt': s.get('prompt')} for s in shots]
    with LOCK:
        task['plan'] = plan
        task['prompts'] = prompts
        task['plan_file'] = os.path.join(task_dir, 'plan.json')
        task['plan_seconds'] = dt
        task['plan_usage'] = obj.get('usage')
        task['updated'] = now()
        save_tasks_locked()
    append_log(task, 'Qwen4 完成 %.2fs（prompt %s / completion %s tokens），开始 8790 校验...' % (
        dt, (obj.get('usage') or {}).get('prompt_tokens'), (obj.get('usage') or {}).get('completion_tokens')))
    sc, val = post_json(BASE_VC + '/api/plan/validate', {'project': plan})
    tl = (val or {}).get('timeline') or {}
    with LOCK:
        task['timeline'] = {k: tl.get(k) for k in
                            ('shot_count', 'total_frames', 'total_seconds', 'target_seconds',
                             'delta_seconds', 'within_tolerance', 'total_cards', 'overlap_frames',
                             'xfade_seconds')}
        save_tasks_locked()
    append_log(task, 'validate HTTP %s errors=%s frames=%s seconds=%s delta=%s within=%s' % (
        sc, (val or {}).get('errors'), tl.get('total_frames'), tl.get('total_seconds'),
        tl.get('delta_seconds'), tl.get('within_tolerance')))
    if sc != 200 or (val or {}).get('errors'):
        raise RuntimeError('计划校验未通过: %s' % ((val or {}).get('errors') or (val or {}).get('error')))
    sc, sv = post_json(BASE_VC + '/api/plan/save', {'name': name, 'project': plan})
    if sc != 200:
        raise RuntimeError('计划保存失败: %s' % sv)
    plan_path = sv.get('path')
    with LOCK:
        task['saved_plan'] = plan_path
        save_tasks_locked()
    append_log(task, '计划已保存: %s' % plan_path)
    return plan


def stop_qwen(task):
    h = qwen_health()
    if not h:
        append_log(task, 'Qwen4 当前未运行，无需停止')
        return
    port = h.get('port')
    cmd = Q4_STOP.get(port)
    if not cmd:
        return
    append_log(task, '停止 Qwen4（端口 %d）释放显存...' % port)
    set_stage(task, 'stopping', '停止 Qwen4 释放显存')
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except Exception as e:
        append_log(task, '停止 Qwen4 异常: %s' % e)
    time.sleep(2)
    append_log(task, 'Qwen4 已停止' if not qwen_health() else 'Qwen4 仍在运行（继续等待显存释放）')


def wait_h3_resources(task, need_free=9000, maxwait=240):
    t0 = time.time()
    last = None
    while time.time() - t0 < maxwait:
        g = gpu_state()
        free = int(g.get('free', -1)) if 'free' in g else -1
        q = compy_queue()
        try:
            h = get_json(BASE_VC + '/api/health', timeout=5)
        except Exception:
            h = {}
        ok = (free >= need_free and q.get('running') == 0 and q.get('pending') == 0
              and h.get('service_ok') is True)
        line = '等待资源: GPU空闲=%sMiB 8188 queue=%s/%s 8790=%s' % (
            free, q.get('running'), q.get('pending'), h.get('service_ok'))
        if line != last:
            append_log(task, line)
            last = line
        if ok:
            append_log(task, '资源就绪（GPU 空闲 %sMiB，队列空，8790 正常）' % free)
            return
        time.sleep(POLL_S)
    raise RuntimeError('等待 H3 资源超时（%ds）：GPU空闲=%sMiB，可能被外部 Ollama 等占用；请稍后重试或先停止占用' % (maxwait, free))


def submit_and_poll(task, plan, name, trial, maxwait, task_dir, label):
    payload = {'project': plan, 'resume': True}
    if trial:
        payload['trial_first'] = True
    sc, res = post_json(BASE_VC + '/api/run', payload, timeout=60)
    if sc != 200 or not res.get('job_id'):
        msg = res.get('error') if isinstance(res, dict) else res
        if sc == 409 and res.get('existing'):
            msg = '项目已有活动任务: %s' % res.get('job_id')
        raise RuntimeError('%s 提交失败: HTTP %s %s' % (label, sc, msg))
    job_id = res['job_id']
    with LOCK:
        if trial:
            task['job_trial_id'] = job_id
        else:
            task['job_full_id'] = job_id
        task['current_job_id'] = job_id
        task['updated'] = now()
        save_tasks_locked()
    append_log(task, '%s 已提交: job_id=%s' % (label, job_id))
    t0 = time.time()
    last_status = None
    while time.time() - t0 < maxwait:
        try:
            job = get_json(BASE_VC + '/api/job/' + job_id, timeout=20)
        except Exception as e:
            time.sleep(POLL_S)
            continue
        st = job.get('state') or {}
        shots = st.get('shots') or []
        sstat = []
        for s in shots:
            sstat.append({'id': s.get('id'), 'status': s.get('status'),
                          'elapsed': s.get('elapsed'),
                          'reused': bool(s.get('reused_cards')) or
                                    (s.get('run_id') and st.get('run_id') and s.get('run_id') != st.get('run_id')),
                          'selected_seed': s.get('selected_seed'),
                          'selected_file': s.get('selected_file')})
        with LOCK:
            task['job_status'] = job.get('status')
            task['shots_status'] = sstat
            task['done_shots'] = sum(1 for x in sstat if x['status'] == 'done')
            task['total_shots'] = int(task.get('shots') or (len(task.get('prompts') or [])) or 1)
            task['updated'] = now()
            save_tasks_locked()
        key = (job.get('status'), tuple((x['id'], x['status']) for x in sstat))
        if key != last_status:
            last_status = key
            append_log(task, '%s 进度: job=%s engine=%s shots=%s' % (
                label, job.get('status'), st.get('status'),
                ' '.join('%s:%s' % (x['id'], x['status']) for x in sstat)))
        if job.get('status') not in ('queued', 'running'):
            atomic_json(os.path.join(task_dir, '%s-job.json' % label), job)
            return job
        time.sleep(POLL_S)
    raise RuntimeError('%s 轮询超时（%ds），任务仍在 8790 后台运行，job_id=%s' % (label, maxwait, job_id))


def run_task(name, params, mode):
    global ACTIVE
    task = TASKS[name]
    task_dir = os.path.join(DATA_DIR, 'tasks', name)
    os.makedirs(task_dir, exist_ok=True)
    try:
        plan = make_plan(task, params, name, task_dir)
        if mode == 'plan':
            with LOCK:
                task['status'] = 'plan_done'
                task['stage'] = '分镜计划已生成（未出片）'
                task['updated'] = now()
                save_tasks_locked()
            append_log(task, '只生成分镜完成；Qwen4 保持运行。可点「开始出片」或在 8790 载入计划手动跑。')
            return
        stop_qwen(task)
        wait_h3_resources(task)
        # 首镜试片
        set_stage(task, 'trial', '真实 H3 首镜试片 s01')
        j1 = submit_and_poll(task, plan, name, True, TRIAL_POLL_MAXWAIT, task_dir, 'trial')
        st1 = j1.get('state') or {}
        s01 = next((s for s in st1.get('shots', []) if s.get('id') == 's01'), {})
        if s01.get('status') != 'done':
            raise RuntimeError('试片 s01 未完成: %s' % (j1.get('error') or s01.get('error') or j1.get('status')))
        append_log(task, '首镜试片完成: s01 done elapsed=%ss seed=%s' % (
            s01.get('elapsed'), s01.get('selected_seed')))
        # 续跑整片
        set_stage(task, 'full', '真实 H3 续跑整片 s02..s%02d' % len(plan.get('shots') or []))
        j2 = submit_and_poll(task, plan, name, False, FULL_POLL_MAXWAIT, task_dir, 'full')
        st2 = j2.get('state') or {}
        fin = st2.get('final') or {}
        if j2.get('status') != 'done' or not fin.get('path'):
            raise RuntimeError('整片未完成: status=%s error=%s' % (j2.get('status'), j2.get('error')))
        fp = fin.get('path')
        url = BASE_VC + '/file?path=' + urllib.parse.quote(fp, safe='')
        with LOCK:
            task['status'] = 'done'
            task['stage'] = '出片完成'
            task['final_path'] = fp
            task['final_url'] = url
            task['final_probe'] = fin.get('probe')
            task['final_parts'] = fin.get('parts')
            task['final_run_id'] = fin.get('run_id')
            task['final_timeline'] = fin.get('timeline')
            task['done_shots'] = len(plan.get('shots') or [])
            task['total_shots'] = len(plan.get('shots') or [])
            task['updated'] = now()
            task['finished'] = now()
            save_tasks_locked()
        append_log(task, '出片完成: %s (%s 段, probe=%s)' % (
            fp, fin.get('parts'), json.dumps(fin.get('probe'), ensure_ascii=False)))
    except Exception as e:
        with LOCK:
            task['status'] = 'error'
            task['stage'] = '失败'
            task['error'] = str(e)
            task['updated'] = now()
            task['finished'] = now()
            save_tasks_locked()
        append_log(task, 'ERROR: ' + str(e))
    finally:
        with LOCK:
            if ACTIVE == name:
                ACTIVE = None


def public_task(t):
    x = json.loads(json.dumps(t, ensure_ascii=False))
    x.pop('plan', None)  # plan is large; detailed in prompts
    x['progress_done'] = int(t.get('done_shots') or 0)
    x['progress_total'] = int(t.get('total_shots') or t.get('shots') or 0)
    x['logs_tail'] = (t.get('logs') or [])[-30:]
    return x


def start_task(params, mode):
    global ACTIVE
    story = (params.get('story') or '').strip()
    if not story:
        raise ValueError('剧情/文案不能为空')
    # strip comment lines like the CLI
    lines = [ln for ln in story.splitlines() if ln.strip() and not ln.lstrip().startswith('#')]
    if not lines:
        raise ValueError('剧情/文案去掉 # 注释后为空')
    story_body = '\n'.join(lines)
    ref_name = os.path.basename(params.get('ref') or 'ref01.png')
    if not os.path.isfile(os.path.join(Q4_INPUT, ref_name)):
        raise ValueError('参考图不存在: ' + ref_name)
    try:
        seconds = float(params.get('seconds', 30))
        per_shot = float(params.get('per_shot', 5))
        shots = int(params.get('shots') or max(1, int(round(seconds / per_shot))))
        steps = int(params.get('steps', 4))
        cards = int(params.get('cards', 1))
        xfade = float(params.get('xfade', 0.25))
        split_spec = parse_split_param(params.get('split'))
    except Exception as e:
        raise ValueError('参数错误: %s' % e)
    if not (1 <= shots <= 48):
        raise ValueError('分镜数需在 1~48 之间')
    if not (0 < seconds <= 600):
        raise ValueError('目标秒数需在 0~600 之间')
    if not (0.5 < per_shot <= 60):
        raise ValueError('每镜秒数需在 0.5~60 之间')
    size = str(params.get('size') or '864x480')
    if not re.fullmatch(r'\d{2,4}x\d{2,4}', size):
        raise ValueError('画幅格式应为 宽x高，如 864x480')
    if not (0 <= xfade <= 60):
        raise ValueError('转场秒数越界')
    with LOCK:
        if ACTIVE:
            raise RuntimeError('已有任务正在执行：%s；请等它完成（单卡串行）' % ACTIVE)
        name = unique_name(params.get('name') or '')
        ACTIVE = name
        task = {
            'id': name, 'name': name, 'mode': mode,
            'status': 'queued', 'stage': '排队中',
            'created': now(), 'updated': now(), 'finished': None,
            'seconds': seconds, 'shots': shots, 'per_shot': per_shot,
            'size': size, 'steps': steps, 'cards': cards, 'xfade': xfade,
            'ref': ref_name, 'split': split_spec, 'split_label': split_label(split_spec),
            'story_preview': story_body[:160], 'story_chars': len(story_body),
            'logs': ['%s 任务创建（%s）· 参考图拆分: %s' % (
                time.strftime('%H:%M:%S'), '只生成分镜' if mode == 'plan' else '真实出片',
                split_label(split_spec))],
            'prompts': [], 'shots_status': [], 'done_shots': 0, 'total_shots': shots,
        }
        TASKS[name] = task
        save_tasks_locked()
    p = dict(params)
    p['story'] = story_body
    p['ref'] = ref_name
    p['seconds'] = seconds
    p['shots'] = shots
    p['per_shot'] = per_shot
    p['size'] = size
    p['steps'] = steps
    p['cards'] = cards
    p['xfade'] = xfade
    p['split'] = split_spec
    th = threading.Thread(target=run_task, args=(name, p, mode), daemon=True)
    th.start()
    return name


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, data, ctype='application/json; charset=utf-8'):
        if isinstance(data, (dict, list)):
            data = json.dumps(data, ensure_ascii=False).encode('utf-8')
        elif isinstance(data, str):
            data = data.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _body(self):
        n = int(self.headers.get('Content-Length') or 0)
        if n > 40 * 1024 * 1024:
            raise ValueError('请求体过大')
        raw = self.rfile.read(n) if n else b'{}'
        return json.loads(raw.decode('utf-8') or '{}')

    def _html(self):
        with open(os.path.join(HERE, 'index.html'), encoding='utf-8') as f:
            return f.read()

    def do_GET(self):
        try:
            u = urllib.parse.urlparse(self.path)
            p = u.path
            qs = urllib.parse.parse_qs(u.query)
            if p in ('/', '/index.html'):
                return self._send(200, self._html(), 'text/html; charset=utf-8')
            if p == '/api/health':
                return self._send(200, {'ok': True, 'service': 'qwen4-video-studio', 'port': PORT})
            if p == '/api/state':
                h = qwen_health()
                try:
                    vc = get_json(BASE_VC + '/api/health', timeout=4)
                except Exception:
                    vc = None
                g = gpu_state()
                cfg = get_config()
                with LOCK:
                    active = ACTIVE
                return self._send(200, {
                    'time': now(), 'qwen': h, 'video_console': vc, 'comfy': compy_queue(),
                    'gpu': g, 'active': active, 'refs': list_refs(),
                    'current_ref': cfg.get('ref') or 'ref01.png',
                    'story_file': STORY_FILE, 'story_chars': len(open(STORY_FILE, encoding='utf-8').read()) if os.path.isfile(STORY_FILE) else 0,
                })
            if p == '/api/story':
                txt = open(STORY_FILE, encoding='utf-8').read() if os.path.isfile(STORY_FILE) else ''
                return self._send(200, {'text': txt, 'path': STORY_FILE})
            if p == '/api/refs':
                return self._send(200, {'items': list_refs(), 'current': get_config().get('ref') or 'ref01.png'})
            if p.startswith('/ref/'):
                name = os.path.basename(urllib.parse.unquote(p[5:]))
                if not name.lower().endswith(IMG_EXTS):
                    return self._send(403, {'error': 'forbidden'})
                fp = os.path.join(Q4_INPUT, name)
                root = os.path.realpath(Q4_INPUT)
                real = os.path.realpath(fp)
                if os.path.commonpath([root, real]) != root or not os.path.isfile(real):
                    return self._send(404, {'error': 'not found'})
                ext = os.path.splitext(name)[1].lower()
                ctype = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp'}.get(ext, 'application/octet-stream')
                data = open(real, 'rb').read()
                return self._send(200, data, ctype)
            if p == '/api/tasks':
                with LOCK:
                    items = [public_task(v) for v in TASKS.values()]
                items.sort(key=lambda x: x.get('created') or '', reverse=True)
                return self._send(200, {'tasks': items, 'active': ACTIVE, 'time': now()})
            if p == '/api/task':
                tid = (qs.get('id') or [''])[0]
                with LOCK:
                    t = TASKS.get(tid)
                if not t:
                    return self._send(404, {'error': 'no such task'})
                return self._send(200, public_task(t))
            return self._send(404, {'error': 'not found'})
        except Exception as e:
            return self._send(500, {'error': str(e)})

    def do_POST(self):
        try:
            u = urllib.parse.urlparse(self.path)
            p = u.path
            body = self._body()
            if p == '/api/story':
                text = str(body.get('text') or '')
                os.makedirs(Q4_INPUT, exist_ok=True)
                tmp = STORY_FILE + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    f.write(text)
                os.replace(tmp, STORY_FILE)
                return self._send(200, {'ok': True, 'chars': len(text), 'path': STORY_FILE})
            if p == '/api/ref/select':
                name = os.path.basename(str(body.get('name') or ''))
                if not name.lower().endswith(IMG_EXTS) or not os.path.isfile(os.path.join(Q4_INPUT, name)):
                    return self._send(400, {'error': '参考图不存在'})
                set_config(ref=name)
                return self._send(200, {'ok': True, 'current': name})
            if p == '/api/ref/upload':
                name = os.path.basename(str(body.get('name') or 'ref-upload.png'))
                name = re.sub(r'[^0-9A-Za-z_.\-\u4e00-\u9fff]+', '_', name)
                if not name.lower().endswith(IMG_EXTS):
                    name += '.png'
                data_url = str(body.get('data_url') or '')
                m = re.match(r'^data:image/[a-zA-Z0-9.+-]+;base64,(.+)$', data_url, re.S)
                if not m:
                    return self._send(400, {'error': '只支持图片文件（png/jpg/webp）'})
                raw = base64.b64decode(m.group(1))
                if len(raw) > 25 * 1024 * 1024:
                    return self._send(400, {'error': '图片超过 25MB'})
                os.makedirs(Q4_INPUT, exist_ok=True)
                dst = os.path.join(Q4_INPUT, name)
                if name == 'ref01.png' and os.path.isfile(dst):
                    bak = os.path.join(Q4_INPUT, 'ref01-backup-%s.png' % time.strftime('%Y%m%d-%H%M%S'))
                    try:
                        open(bak, 'wb').write(open(dst, 'rb').read())
                    except Exception:
                        pass
                with open(dst, 'wb') as f:
                    f.write(raw)
                set_config(ref=name)
                return self._send(200, {'ok': True, 'name': name, 'size': len(raw)})
            if p == '/api/plan':
                name = start_task(body, 'plan')
                return self._send(200, {'ok': True, 'id': name})
            if p == '/api/run':
                name = start_task(body, 'full')
                return self._send(200, {'ok': True, 'id': name})
            if p == '/api/stop_qwen':
                h = qwen_health()
                if not h:
                    return self._send(200, {'ok': True, 'note': 'Qwen4 未运行'})
                cmd = Q4_STOP.get(h.get('port'))
                if cmd:
                    subprocess.run(cmd, capture_output=True, text=True, timeout=60)
                return self._send(200, {'ok': True, 'stopped': not bool(qwen_health())})
            if p == '/api/task/delete':
                tid = sanitize_name(body.get('id'))
                with LOCK:
                    if ACTIVE == tid:
                        return self._send(409, {'error': '任务正在运行，不能删除记录'})
                    TASKS.pop(tid, None)
                    save_tasks_locked()
                return self._send(200, {'ok': True})
            return self._send(404, {'error': 'not found'})
        except ValueError as e:
            return self._send(400, {'error': str(e)})
        except RuntimeError as e:
            return self._send(409, {'error': str(e)})
        except Exception as e:
            return self._send(500, {'error': str(e)})


def main():
    global TASKS
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
    os.makedirs(DATA_DIR, exist_ok=True)
    loaded = load_json(TASKS_FILE, {})
    if isinstance(loaded, dict):
        TASKS = loaded
    changed = False
    for t in TASKS.values():
        if isinstance(t, dict) and t.get('status') in ('queued', 'planning', 'stopping', 'trial', 'full', 'waiting'):
            t['status'] = 'interrupted'
            t['stage'] = '服务重启中断（请重新运行）'
            logs = t.setdefault('logs', [])
            logs.append('%s 服务重启，任务标记为 interrupted' % time.strftime('%H:%M:%S'))
            changed = True
    if changed:
        save_tasks_locked()
    srv = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    srv.daemon_threads = True
    print('qwen4-video-studio http://127.0.0.1:%d/' % PORT, flush=True)
    srv.serve_forever()


if __name__ == '__main__':
    main()
