"""Compact read-only pages use real React with offline API fixtures."""
import os
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import pytest

pytestmark = pytest.mark.skipif(not os.getenv('BACKTEST_BROWSER_URL'), reason='preview not requested')


def test_compact_dashboard_models_news_settings_and_mobile():
    from playwright.sync_api import sync_playwright, expect
    ranks = [{'code':str(600000+i), 'name':f'测试股票{i}', 'rank':i+1, 'model_score':.98-i*.01,
              'member_1_rank_pct':.95, 'member_2_rank_pct':.96, 'date':'2026-11-27', 'prediction_date':'2026-11-30'} for i in range(55)]
    table = {'records':[{'name':'model-1','score':.045}], 'total':1}
    data = {
        '/api/v1/web/dashboard/summary': {'ranking':{'available':True,'total':len(ranks)}, 'model':{'backend':'ensemble'},
            'news':{'available':True,'total':3},'backtest':{'available':True,'metrics':{}},'feature_flags':{}},
        '/api/v1/web/dashboard/rankings/overview': {'points':[{k:r[k] for k in ('code','model_score')} for r in ranks[:50]]},
        '/api/v1/web/dashboard/data-freshness': [
            {'key':'raw_data','label':'行情日表','kind':'trade_date','status':'ready','trade_date':'2026-11-27','expected_date':'2026-11-27'},
            {'key':'feature_data','label':'Alpha158 因子','kind':'trade_date','status':'missing','trade_date':None,'expected_date':'2026-11-27'},
            {'key':'ranking','label':'榜单信号','kind':'trade_date','status':'stale','trade_date':'2026-09-22','expected_date':'2026-11-27'},
        ],
        '/api/v1/web/models/metrics': {'metrics':{'rank_ic':.045},'selected_strategy':{'backend':'ensemble'}},
        '/api/v1/web/models/catalog': table,
        '/api/v1/web/models/search-results': {'candidates':table,'master_backtests':table,'target_results':table,'errors':{'records':[],'total':0}},
        '/api/v1/web/news/events': {'records':[{'event_id':'news-1','title':'布局验证公告','source':'测试来源','summary':'完整摘要内容','url':'https://example.com/news'}],'total':1},
        '/api/v1/web/settings': {'universe':'共享股票池','model_backend':'ensemble','model_version':'v1','default_topk':15,'current_user_id':'layout-user',
            'market_data':{'mode':'shared','personal_download_enabled':False}},
    }
    data.update({
        '/api/v1/web/stocks/600000': {'stock_code':'600000','name':'测试股票0','event_count':1,'ranking':ranks[0],'market':{'close':12.3}},
        '/api/v1/web/stocks/600000/history': {'records':[{'date':'2026-11-26','close':12},{'date':'2026-11-27','close':12.3}],'total':2},
        '/api/v1/web/stocks/600000/explanation': {'available':True,'cached':'测试缓存，不调用模型'},
        '/api/v1/web/monitor/summary': {'snapshot':{'overall_status':'ok','alert_count':0},'alerts':[]},
        '/api/v1/web/monitor/services': {'agent_runtime':{'status':'ok','running':0}},
        '/api/v1/web/monitor/history': {'records':[{'trade_date':'2026-11-27','alert_count':0}],'total':1},
        '/api/v1/web/monitor/alerts': {'records':[],'total':0},
    })
    errors, writes = [], []
    summary_requests = []
    table_requests = []
    def reply(route):
        request = route.request
        path = urlparse(request.url).path
        if request.method not in ('GET','HEAD'): writes.append(path)
        if path == '/api/v1/auth/me':
            route.fulfill(json={'user':{'user_id':'layout-user','display_name':'布局测试','role':'user'}}); return
        if path == '/api/v1/web/dashboard/summary' and not summary_requests:
            summary_requests.append(route)
            return
        if path == '/api/v1/health': value={'status':'ok','version':'test','deployment_mode':'test'}
        elif path == '/api/v1/tasks': value=[]
        elif path == '/api/v1/web/dashboard/rankings':
            query = parse_qs(urlparse(request.url).query)
            offset, limit = int(query['offset'][0]), int(query['limit'][0])
            if query.get('view') == ['table']:
                table_requests.append((offset, limit))
            value = {'records':ranks[offset:offset+limit], 'total':len(ranks)}
        elif path in data: value=data[path]
        else:
            route.fulfill(status=404,json={'detail':'offline fixture'}); return
        route.fulfill(json={'success':True,'data':value,'request_id':'layout-test'})
    with sync_playwright() as pw:
        executable = os.getenv('CHROMIUM_EXECUTABLE')
        browser = pw.chromium.launch(headless=True, **({'executable_path':executable} if executable else {}))
        page = browser.new_page(viewport={'width':1440,'height':900}, locale='zh-CN')
        page.route('**/api/v1/**', reply)
        page.on('pageerror', lambda error: errors.append(str(error)))
        base = os.environ['BACKTEST_BROWSER_URL']
        Path('browser-results').mkdir(exist_ok=True)
        for route, title in [('/dashboard','首页 / 预测排名'),('/models/metrics','模型指标'),('/models/search','模型搜索与回测'),('/news','新闻事件'),('/settings','系统设置'),('/stocks/600000','个股详情'),('/monitor','系统监控'),('/platform','React 基础设施与公共合同'),('/runtime','Task API 与 SSE 验证')]:
            page.goto(base+route)
            expect(page.get_by_role('heading',name=title,exact=True)).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            if route == '/dashboard':
                expect(page.locator('.dashboard-primary')).to_contain_text('测试股票14')
                assert table_requests == [(0,20)]
                # The ranking is already usable with the summary response still pending.
                summary_requests[0].fulfill(json={'success':True, 'data':data['/api/v1/web/dashboard/summary'], 'request_id':'layout-test'})
                page.locator('.ant-pagination-item-2').click()
                expect(page.locator('.dashboard-primary tr[data-row-key]').first).to_contain_text('测试股票20')
                assert table_requests[-1] == (20,20)
                expect(page.locator('.chart-range')).to_contain_text('600049')
                for text in ('应到交易日 2026-11-27', '行情日表', 'Alpha158 因子', '暂无数据', '榜单信号', '2026-09-22', '数据滞后'):
                    expect(page.locator('.dashboard-secondary')).to_contain_text(text)
                page.screenshot(path='browser-results/compact-ranking.png')
            if route == '/news':
                page.get_by_role('button',name='查看详情',exact=True).click()
                expect(page.get_by_role('dialog')).to_contain_text('完整摘要内容')
                expect(page.get_by_role('link',name='查看原文 ↗')).to_have_attribute('href','https://example.com/news')
                page.keyboard.press('Escape')
            if route == '/settings':
                expect(page.get_by_text('所有用户使用同一份现有数据库数据')).to_be_visible()
                assert page.locator('input[type=password]').input_value() == ''
                page.screenshot(path='browser-results/compact-settings.png')
        page.set_viewport_size({'width':390,'height':844})
        page.goto(base+'/dashboard')
        expect(page.locator('.dashboard-primary')).to_contain_text('测试股票0')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        page.screenshot(path='browser-results/compact-ranking-mobile.png')
        assert not writes, writes
        assert not errors, errors
        browser.close()


def test_dashboard_switch_account_does_not_show_previous_cache():
    from playwright.sync_api import sync_playwright, expect

    owner = "sample_a"
    pending = []

    def reply(route):
        nonlocal owner
        path = urlparse(route.request.url).path
        if path == '/api/v1/auth/logout':
            owner = ''
            return route.fulfill(json={})
        if path in ('/api/v1/auth/me', '/api/v1/auth/login'):
            if path.endswith('login'):
                owner = route.request.post_data_json['username']
            return route.fulfill(json={'user':{'user_id':owner,'display_name':owner,'role':'user'}})
        if path.endswith('/summary'):
            value = {'ranking':{'total':1,'available':True},'model':{'backend':owner+'-model'},
                     'news':{'total':0,'available':False},'backtest':{'available':False,'metrics':{}},'feature_flags':{}}
        elif path.endswith('/rankings'):
            if owner == 'sample_b':
                pending.append(route)
                return
            value = {'records':[{'code':'000001','rank':1,'name':'第一账号记录'}],'total':1}
        elif path.endswith('/overview'):
            value = {'points':[]}
        else:
            value = []
        route.fulfill(json={'success':True,'data':value,'request_id':'account-test'})

    with sync_playwright() as pw:
        binary = os.getenv('CHROMIUM_EXECUTABLE')
        browser = pw.chromium.launch(headless=True, **({'executable_path':binary} if binary else {}))
        page = browser.new_page()
        page.route('**/api/v1/**', reply)
        page.goto(os.environ['BACKTEST_BROWSER_URL']+'/dashboard')
        expect(page.get_by_text('第一账号记录')).to_be_visible()
        expect(page.get_by_text('sample_a-model')).to_be_visible()
        page.get_by_test_id('user-menu').click()
        page.get_by_text('退出登录').click()
        page.get_by_placeholder('用户名', exact=True).fill('sample_b')
        page.get_by_placeholder('密码', exact=True).fill('fixture-password')
        with page.expect_request(lambda req: '/dashboard/rankings?' in req.url):
            page.locator('button[type=submit]:visible').click()
        expect(page.get_by_text('sample_b-model')).to_be_visible()
        expect(page.get_by_text('第一账号记录')).to_have_count(0)
        expect(page.get_by_text('sample_a-model')).to_have_count(0)
        pending[0].fulfill(json={'success':True,'data':{'records':[],'total':0},'request_id':'empty'})
        expect(page.get_by_text('最新预测排名 · 0 条')).to_be_visible()
        browser.close()
