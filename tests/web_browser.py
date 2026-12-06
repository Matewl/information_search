#!/usr/bin/env python3
"""Optional browser QA against a running local server; pip install playwright."""
import argparse
import json
from pathlib import Path
from playwright.sync_api import sync_playwright, expect

p = argparse.ArgumentParser()
p.add_argument('--url', default='http://127.0.0.1:8765')
p.add_argument('--screenshots', type=Path, default=Path('benchmarks/screenshots'))
args = p.parse_args()
args.screenshots.mkdir(parents=True, exist_ok=True)
with sync_playwright() as runtime:
    browser = runtime.chromium.launch(channel='chrome', headless=True)
    page = browser.new_page(viewport={'width':1440,'height':1050}, device_scale_factor=1)
    errors=[]
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(args.url)
    page.wait_for_function("document.querySelector('#index').options.length > 1")
    options=page.locator('#index option').evaluate_all('(els) => els.map(e=>({value:e.value,text:e.textContent}))')
    key=next(o['value'] for o in options if o['text'].startswith('nfcorpus '))
    page.locator('#index').select_option(key)
    page.locator('#query').fill('nutrition health')
    page.locator('#limit').select_option('10')
    page.locator('#search-button').click()
    expect(page.locator('.result')).to_have_count(10, timeout=30000)
    page.locator('.result').first.hover()
    expect(page.locator('#preview')).to_be_visible()
    expect(page.locator('#preview-source')).to_have_text('Текст из корпуса', timeout=10000)
    assert len(page.locator('#preview-text').inner_text())>30
    page.screenshot(path=str(args.screenshots/'search-desktop.png'), full_page=False)
    page.keyboard.press('Escape')
    expect(page.locator('#preview')).to_be_hidden()
    page.locator('#mode').select_option('boolean')
    page.locator('#query').fill('nutrition AND health')
    page.locator('#count').check()
    page.locator('#search-button').click()
    expect(page.locator('#results')).to_have_attribute('aria-busy','false',timeout=30000)
    assert page.locator('.result').count()>0
    expect(page.locator('#weight-section')).to_be_hidden()
    page.locator('#query').fill('nutrition AND (')
    page.locator('#search-button').click()
    expect(page.locator('#error')).to_be_visible(timeout=30000)
    page.locator('#mode').select_option('l1')
    page.locator('#preset').select_option('equal')
    assert page.locator('.weight').first.input_value()=='1'
    page.locator('#query').fill('nutrition health')
    page.locator('#search-button').click()
    expect(page.locator('.result')).to_have_count(10,timeout=30000)
    page.set_viewport_size({'width':390,'height':844})
    page.locator('#mobile-settings').click()
    expect(page.locator('#settings')).to_be_visible()
    page.locator('#close-settings').click()
    expect(page.locator('#settings')).to_be_hidden()
    page.locator('.preview-trigger').first.click()
    expect(page.locator('#preview')).to_be_visible()
    expect(page.locator('#preview-source')).to_have_text('Текст из корпуса')
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.screenshot(path=str(args.screenshots/'search-mobile.png'), full_page=False)
    page.locator('#preview-close').click()
    expect(page.locator('#preview')).to_be_hidden()
    page.set_viewport_size({'width':1440,'height':1050})
    payload={'index':key,'matches':1,'hits':[{'doc_id':0,'id':'x','title':'<img src=x onerror="window.attacked=true">',
              'url':'javascript:window.attacked=true','score':1,'snippet':'<script>window.attacked=true</script>'}],
              'elapsed_ms':1,'mode':'l1'}
    page.route('**/api/search',lambda route:route.fulfill(json=payload))
    page.locator('#search-button').click()
    expect(page.locator('.result')).to_have_count(1)
    assert '<img' in page.locator('.result h2').inner_text()
    assert page.locator('.result img,.result script').count()==0
    assert page.evaluate('window.attacked') is None
    assert page.locator('.result h2 a').get_attribute('href')=='#'
    assert not errors,errors
    print('PASS browser: search, settings, L0, errors, hover, Escape, mobile preview, no overflow, safe rendering')
    browser.close()
