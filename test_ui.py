# -*- coding: utf-8 -*-
import json, sys
from playwright.sync_api import sync_playwright

BASE = 'http://127.0.0.1:8795/'
OUT = r'<WORKSPACE>\agentworkplace3\qwen4-video\ui-check.png'


def main():
    pw = sync_playwright().start()
    br = pw.chromium.launch(channel='chrome', headless=True)
    ctx = br.new_context(viewport={'width': 1440, 'height': 1000})
    page = ctx.new_page()
    errs = []
    page.on('pageerror', lambda e: errs.append(str(e)))
    page.goto(BASE, wait_until='load')
    page.wait_for_function("document.querySelectorAll('#statusBox .st').length >= 4", timeout=15000)
    page.wait_for_function("document.querySelector('#story').value.length > 20", timeout=10000)
    info = page.evaluate("""() => ({
      title: document.title,
      status: document.querySelector('#statusBox').innerText,
      storyChars: document.querySelector('#story').value.length,
      refs: [...document.querySelectorAll('#refSel option')].map(o => o.value),
      refImg: document.querySelector('#refImg').naturalWidth + 'x' + document.querySelector('#refImg').naturalHeight,
      buttons: [...document.querySelectorAll('button')].map(b => b.textContent.trim()),
      taskList: document.querySelector('#taskList').innerText.slice(0, 120),
      detail: document.querySelector('#detail').innerText.slice(0, 120),
      shotVal: document.querySelector('#pShots').value,
      secVal: document.querySelector('#pSeconds').value,
    })""")
    print(json.dumps(info, ensure_ascii=False, indent=2))
    page.screenshot(path=OUT, full_page=True)
    print('page_errors', errs)
    br.close(); pw.stop()
    ok = (not errs and info['refImg'] and 'x' in info['refImg'] and info['refImg'] != '0x0'
          and any('开始出片' in b for b in info['buttons']) and any('只生成分镜' in b for b in info['buttons']))
    print('UI_CHECK', 'PASS' if ok else 'FAIL')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
