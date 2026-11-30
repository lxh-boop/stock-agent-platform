"""Built React in Chromium: approval recovery, research SSE and save retries."""
import json
import os
from pathlib import Path
import re
from urllib.parse import parse_qs, urlparse

import pytest

pytestmark = pytest.mark.skipif(not os.getenv('BACKTEST_BROWSER_URL'), reason='browser preview not requested')
USER, SESSION = 'agent-browser', 'research-session'
APPROVAL = 'lg_approve_' + 'a' * 64
RUN = '11111111-1111-4111-8111-111111111111'
STRATEGY = '22222222-2222-4222-8222-222222222222'


def task(ident, kind, status='queued'):
    return {'task_id':ident,'task_type':kind,'owner_id':USER,'session_id':SESSION,'status':status,
            'progress':1 if status=='succeeded' else .1,'message':'研究测试任务','created_at':'2026-11-18T08:00:00Z',
            'updated_at':'2026-11-18T08:00:01Z','started_at':'2026-11-18T08:00:01Z','finished_at':None,
            'timeout_seconds':3600,'max_retries':0,'attempt':0,'cancel_requested':False}


@pytest.fixture
def agent_browser(request):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        executable = os.getenv('CHROMIUM_EXECUTABLE_PATH')
        browser = pw.chromium.launch(headless=True, **({'executable_path':executable,'chromium_sandbox':True} if executable else {}))
        context = browser.new_context(viewport={'width':1440,'height':1100}, locale='zh-CN')
        page = context.new_page()
        page.set_default_timeout(10000)
        state = {'decision':'','resumed':False,'release':True,'acknowledged':False,'research':None,'save_fail':False,
                 'saved':False,'confirm_fail':False,'calls':[],'unexpected':[],'messages':[],'errors':[], 'node_events':[]}
        page.on('pageerror', lambda err: state['errors'].append(str(err)))

        def reply(route):
            req = route.request
            path = urlparse(req.url).path
            query = parse_qs(urlparse(req.url).query)
            body = req.post_data_json if req.post_data else None
            state['calls'].append((req.method,path,body))
            data, status = {}, 200
            if path == '/api/v1/auth/me':
                route.fulfill(json={'user':{'user_id':USER,'display_name':'研究测试','role':'user'}}); return
            if path == '/api/v1/health': data={'status':'ok','version':'test','deployment_mode':'test'}
            elif path == '/api/v1/web/agent/sessions':
                data={'records':[{'conversation_id':SESSION,'user_id':USER,'title':'策略研究测试','status':'active',
                    'language':'zh','created_at':'2026-11-18','updated_at':'2026-11-18','last_message_at':'','last_run_id':''}],'total':1}
            elif path.endswith('/messages'):
                data={'records':state['messages'],'total':len(state['messages'])}
            elif path.endswith('/strategy-proposal'): data={'available':False,'proposal':None,'versions':[]}
            elif path == '/api/v1/web/agent/pending-actions':
                records=[] if state['resumed'] else [{'proposal_id':APPROVAL,'plan_id':APPROVAL,'source':'langgraph',
                    'proposal_version':1,'payload_hash':'b'*64,'conversation_id':SESSION,'run_id':'run-fixture',
                    'intent':'run_strategy_backtest','operation_type':'run_strategy_backtest','confirmation_status':'pending',
                    'execution_status':'queued' if state['decision'] else 'pending','decision':state['decision'],
                    'task_id':'resume-test' if state['decision'] else '', 'can_retry':not state['decision'],
                    'created_at':'2026-11-18T08:00:00Z','expires_at':'2026-11-19T08:00:00Z',
                    'before_state_summary':{},'proposed_changes':{'name':'趋势策略','factors':['MA5'],'initial_cash':1000000},
                    'after_state_preview':{},'warnings':[],'validation_results':{},'confirmation_phrase':'CONFIRM-AAAAAA'}]
                data={'records':records,'total':len(records)}
            elif path.endswith('/confirm') or path.endswith('/reject'):
                if state['confirm_fail']:
                    state['confirm_fail']=False
                    route.fulfill(status=503,json={'detail':'请重试审批'}); return
                state['decision']='approved' if path.endswith('/confirm') else 'rejected'
                assert body['conversation_id']==SESSION
                if state['decision']=='approved': assert body['confirmation_text']=='CONFIRM-AAAAAA'
                data={'request_id':body['request_id'],'idempotency_key':body['idempotency_key'],'task':task('resume-test','agent.resume')}
            elif path == '/api/v1/tasks':
                kind=query.get('task_type',[''])[0]
                if kind=='backtest.run': data=[state['research']] if state['research'] else []
                elif kind=='agent.resume' and state['decision'] and not state['acknowledged']:
                    data=[task('resume-test','agent.resume','succeeded' if state['resumed'] else 'queued')]
                else: data=[]
            elif path == '/api/v1/tasks/resume-test':
                data=task('resume-test','agent.resume','succeeded' if state['resumed'] else 'queued')
                data['node_events']=state['node_events']
            elif path == '/api/v1/tasks/resume-test/events':
                if state['release']:
                    state['resumed']=True
                    if state['decision']=='approved': state['research']=task('research-test','backtest.run','running')
                    done=task('resume-test','agent.resume','succeeded')
                    done['result']={'success':True,'run_id':'run-fixture','answer':'研究请求已提交' if state['decision']=='approved' else '已拒绝本次研究操作'}
                    stream='event: task-complete\ndata: '+json.dumps({'task':done})+'\n\n'
                else:
                    events=state['node_events'] or [{'task_id':'resume-test','sequence':1,'event_type':'started','data':{'message':'恢复审批中'},'created_at':'2026-11-18'}]
                    stream=''.join('id: '+str(event['sequence'])+'\nevent: task-event\ndata: '+json.dumps(event)+'\n\n' for event in events)
                route.fulfill(content_type='text/event-stream',body=stream); return
            elif path == '/api/v1/tasks/research-test/events':
                done=task('research-test','backtest.run','succeeded')
                done['result']={'run_id':RUN,'kind':'backtest'}
                state['research']=done
                route.fulfill(content_type='text/event-stream',body='event: task-complete\ndata: '+json.dumps({'task':done})+'\n\n'); return
            elif path.endswith('/finalize-task'):
                assert body['task_id']=='resume-test'
                data={'message_id':'assistant-completed','conversation_id':SESSION,'user_id':USER,'role':'assistant',
                    'content':'研究请求已提交' if state['decision']=='approved' else '已拒绝本次研究操作',
                    'run_id':'','created_at':'2026-11-18T08:00:02Z','language':'zh'}
                state['messages']=[data]
            elif path.endswith('/acknowledge'):
                state['acknowledged']=True
                data=task('resume-test','agent.resume','succeeded')
            elif path == '/api/v1/web/strategies/from-report':
                assert body['run_id']==RUN and body['confirmed'] is True
                if state['save_fail']:
                    state['save_fail']=False
                    route.fulfill(status=503,json={'detail':'请重试保存'}); return
                state['saved']=True
                data={'strategy_id':STRATEGY,'version':1,'latest_run_id':RUN,'spec':{'name':'趋势策略'}}
            else:
                state['unexpected'].append(path)
                status=404; data={'detail':'unexpected endpoint'}
            route.fulfill(status=status,json={'success':True,'data':data})

        page.route('**/api/v1/**',reply)
        page.goto(os.environ['BACKTEST_BROWSER_URL']+'/agent')
        page.get_by_test_id('agent-composer-input').wait_for()
        try:
            yield page,state
        finally:
            directory=Path('browser-results'); directory.mkdir(exist_ok=True)
            page.screenshot(path=str(directory/(request.node.name+'.png')),full_page=True)
            (directory/(request.node.name+'.html')).write_text(page.content(),encoding='utf-8')
            (directory/(request.node.name+'.json')).write_text(json.dumps(state,ensure_ascii=False,indent=2),encoding='utf-8')
            context.close(); browser.close()
        assert not state['errors'],state['errors']
        assert not state['unexpected'],state['unexpected']


def decide(page, confirm=True):
    page.get_by_role('tab',name=re.compile('审批')).click()
    panel=page.get_by_role('tabpanel').filter(has=page.get_by_text(APPROVAL,exact=False))
    panel.get_by_role('button',name=re.compile('^确.?认$' if confirm else '^拒.?绝$')).click()
    dialog=page.get_by_role('dialog')
    if confirm: dialog.get_by_placeholder('CONFIRM-AAAAAA').fill('CONFIRM-AAAAAA')
    dialog.get_by_role('button',name=re.compile('^确认执行$' if confirm else '^拒.?绝$')).click()


def test_agent_approval_research_sse_and_idempotent_save_retry(agent_browser):
    from playwright.sync_api import expect
    page,state=agent_browser
    assert not any(path.endswith('/confirm') for _,path,_ in state['calls'])
    decide(page)
    page.get_by_role('tab', name='研究', exact=True).click()
    research=page.get_by_test_id('agent-research-tasks')
    expect(research.get_by_role('link',name='查看研究报告')).to_have_attribute('href',f'/strategies?report={RUN}')
    expect(page.get_by_test_id('agent-composer-input')).to_be_enabled()
    state['save_fail']=True
    research.get_by_role('button',name='保存策略',exact=True).click()
    page.get_by_role('dialog').get_by_role('button',name=re.compile('确.?定')).click()
    expect(page.get_by_text('请重试保存',exact=True)).to_be_visible()
    page.get_by_role('dialog').get_by_role('button',name=re.compile('确.?定')).click()
    expect(page.get_by_text('已从完成报告保存策略',exact=True)).to_be_visible()
    saves=[body for _,path,body in state['calls'] if path=='/api/v1/web/strategies/from-report']
    assert len(saves)==2 and saves[0]['request_id']==saves[1]['request_id']
    assert state['saved']


def test_agent_reject_never_creates_a_research_task(agent_browser):
    from playwright.sync_api import expect
    page,state=agent_browser
    decide(page,confirm=False)
    expect(page.get_by_text('已拒绝本次研究操作',exact=True)).to_be_visible()
    expect(page.get_by_test_id('agent-composer-input')).to_be_enabled()
    assert state['research'] is None
    assert not any(path.endswith('/confirm') for _,path,_ in state['calls'])


def test_agent_resume_recovery_after_refresh_does_not_resubmit_approval(agent_browser):
    from playwright.sync_api import expect
    page,state=agent_browser
    state['release']=False
    decide(page)
    expect(page.get_by_test_id('agent-composer-input')).to_be_disabled()
    state['release']=True
    page.reload()
    page.get_by_role('tab', name='研究', exact=True).click()
    expect(page.get_by_test_id('agent-research-tasks').get_by_role('link',name='查看研究报告')).to_be_visible()
    assert len([1 for _,path,_ in state['calls'] if path.endswith('/confirm')])==1
    assert state['resumed']


def test_agent_confirmation_error_preserves_input_and_same_request(agent_browser):
    from playwright.sync_api import expect
    page,state=agent_browser
    state['confirm_fail']=True
    decide(page)
    expect(page.get_by_text('请重试审批',exact=True)).to_be_visible()
    dialog=page.get_by_role('dialog')
    expect(dialog.get_by_placeholder('CONFIRM-AAAAAA')).to_have_value('CONFIRM-AAAAAA')
    dialog.get_by_role('button',name=re.compile('确认执行')).click()
    page.get_by_role('tab', name='研究', exact=True).click()
    expect(page.get_by_test_id('agent-research-tasks').get_by_role('link',name='查看研究报告')).to_be_visible()
    controls=[body for _,path,body in state['calls'] if path.endswith('/confirm')]
    assert len(controls)==2 and controls[0]['request_id']==controls[1]['request_id']
    assert controls[0]['idempotency_key']==controls[1]['idempotency_key']


def test_agent_nodes_update_before_run_finishes_and_survive_refresh(agent_browser):
    from playwright.sync_api import expect
    page,state=agent_browser
    def node(sequence, ident, status, label):
        return {'task_id':'resume-test','sequence':sequence,'event_type':'node','created_at':'2026-11-18',
                'data':{'node_id':ident,'kind':'tool','label':label,'status':status,'duration_ms':1200}}
    state['release']=False
    state['node_events']=[node(2,'first','succeeded','读取共享排名'), node(3,'second','running','查询新闻')]
    decide(page)
    panel=page.get_by_test_id('agent-task-panel')
    expect(panel.locator('[data-node-status="succeeded"]')).to_have_count(1)
    expect(panel.locator('[data-node-status="running"]')).to_have_count(1)
    expect(panel.locator('[role="progressbar"]')).to_have_count(0)
    state['node_events'].append(node(4,'second','succeeded','查询新闻'))
    expect(panel.locator('[data-node-status="succeeded"]')).to_have_count(2)
    expect(page.get_by_test_id('agent-composer-input')).to_be_disabled()
    page.reload()
    expect(page.get_by_test_id('agent-task-panel').locator('[data-node-status="succeeded"]')).to_have_count(2)
    assert not state['resumed']


def test_agent_compact_layout_keeps_composer_visible(agent_browser):
    from playwright.sync_api import expect
    page, state = agent_browser
    state['messages'] = [{'message_id':'layout-message','role':'assistant',
                          'created_at':'2026-11-30T06:00:00Z','content':'研究结果\n\n' + ('这是一段用于验证长对话滚动的研究内容。\n\n' * 60)}]
    page.set_viewport_size({'width':1280,'height':720})
    page.reload()
    composer = page.get_by_test_id('agent-composer-input')
    expect(page.get_by_test_id('agent-message-list')).to_contain_text('研究结果')
    box = composer.bounding_box()
    assert box and box['y'] + box['height'] <= 720
    assert page.get_by_test_id('agent-message-list').bounding_box()['height'] > 450
    expect(page.get_by_text('快捷提问：', exact=True)).to_have_count(0)
    page.get_by_role('button', name='专注阅读', exact=True).click()
    expect(page.get_by_label('执行与详情', exact=True)).to_be_hidden()
    expect(page.get_by_test_id('agent-conversation-list')).to_be_hidden()
    page.get_by_role('button', name='退出专注', exact=True).click()
    page.set_viewport_size({'width':390,'height':844})
    page.reload()
    expect(composer).to_be_visible()
    box = composer.bounding_box()
    assert box and box['y'] + box['height'] <= 844
    expect(page.get_by_label('执行与详情', exact=True)).to_be_hidden()
    page.get_by_role('button', name='节点 / 详情', exact=True).click()
    expect(page.get_by_label('执行与详情', exact=True)).to_be_visible()

def test_agent_message_scroll_preserves_auto_hiding_navigation(agent_browser):
    from playwright.sync_api import expect
    page, state = agent_browser
    state['messages'] = [{'message_id':'nav-message','role':'assistant','created_at':'2026-11-30T06:00:00Z',
                          'content':'\n\n'.join(['长对话滚动验证'] * 100)}]
    page.reload()
    messages = page.get_by_test_id('agent-message-list')
    expect(messages).to_contain_text('长对话滚动验证')
    messages.evaluate('(el) => el.scrollTop = 200')
    expect(page.locator('#app-navigation-header')).to_have_class(__import__('re').compile('app-header--collapsed'))
    page.get_by_role('button', name=__import__('re').compile('展开导航')).click()
    expect(page.locator('#app-navigation-header')).not_to_have_class(__import__('re').compile('app-header--collapsed'))
    messages.evaluate('(el) => el.scrollTop = 400')
    expect(page.locator('#app-navigation-header')).to_have_class(__import__('re').compile('app-header--collapsed'))
    messages.evaluate('(el) => el.scrollTop = 0')
    expect(page.locator('#app-navigation-header')).not_to_have_class(__import__('re').compile('app-header--collapsed'))
