# -*- coding: utf-8 -*-
import json, os, shutil, time
# 1) open_console.ps1 -> UTF-8 BOM + CRLF
p = r'<WORKSPACE>\agentworkplace3\qwen4-video\open_console.ps1'
data = open(p, 'rb').read()
if data.startswith(b'\xef\xbb\xbf'):
    data = data[3:]
data = data.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
open(p, 'wb').write(b'\xef\xbb\xbf' + data)
print('ps1 BOM ok', open(p, 'rb').read()[:3].hex())

# 2) register in service-dashboard services.json (with backup)
svc = r'<WORKSPACE>\service-dashboard\data\services.json'
bak = r'<WORKSPACE>\brain\surveys\20261221-video-console-qwen4\desktop-fix\services.json.bak-' + time.strftime('%Y%m%d-%H%M%S')
os.makedirs(os.path.dirname(bak), exist_ok=True)
shutil.copyfile(svc, bak)
items = json.load(open(svc, encoding='utf-8'))
entry = {
    'id': 'qwen4-video',
    'name': 'Qwen4 出片台（8795）',
    'command': r'C:\py\pythonw.exe <WORKSPACE>\agentworkplace3\qwen4-video\server.py',
    'cwd': r'<WORKSPACE>\agentworkplace3\qwen4-video',
    'health_url': 'http://127.0.0.1:8795/api/health',
    'stop_command': r'''powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -like '*qwen4-video\server.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"''',
}
items = [x for x in items if x.get('id') != 'qwen4-video'] + [entry]
tmp = svc + '.tmp'
json.dump(items, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
os.replace(tmp, svc)
print('registered services count', len(items), 'backup', bak)
