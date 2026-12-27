"""Offline Edge smoke for the manager iframe. Pass an optional screenshot directory."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading

from playwright.sync_api import sync_playwright

ASSETS = Path(__file__).resolve().parents[1] / "pages/manager"
MOCK = """
const now = Math.floor(Date.now()/1000);
const later = n => new Date((now + n*60)*1000).toISOString();
const users = Array.from({length:300}, (_,i) => {
  const status = i%30===1?'attention':i%30===2?'pending':i%30===4?'unknown':'healthy';
  const roles = 1+(i*7+2)%4, accounts=Math.min(1+i%2, roles);
  return {qq:'Demo-'+String(1000+((i*73+281)%900)), status, roles, accounts, last_updated:now-40-i*156,
    success: status==='healthy'?roles:0, failed:status==='attention'?roles:0,
    pending: status==='pending'?roles:0, unknown:status==='unknown'?roles:0};
});
const sum = k => users.reduce((a,u)=>a+u[k],0);
const totals = Object.fromEntries(['roles','success','pending','failed','accounts'].map(k=>[k,sum(k)]));
const targets = ['蜗牛俱乐部','攻略交流群','远航小队'].map((identifier,i)=>({
  identifier, kind:'group', platform:'QQ', label:'群聊', target:'demo-'+i
}));
const authors = ['蜗牛观察站','不思议研究所','小蜗的冒险笔记','每日密令速报','旅行蜗牛','远航图鉴'].map((name,i)=>({
  name,saved:true,cached:true,cache_readable:true,article_count:[318,206,172,95,68,41][i],
  latest_article_at:now-(i+1)*8130,cache_updated_at:now-(i+1)*750,
  public_sources:[{status:'ok'}]
}));
const job = {label:'攻略更新监控',next_run_time:later(23)};
const base = {generated_at:now,version:'v1.18.2'};
const signin = {...base,users,
  stats:{...totals,users:300,attention:sum('failed'),success_rate:100*sum('success')/(sum('failed')+sum('success')),
    pending_web_requests:1,pending_web_roles:2},
  pending:{qq_count:1,roles:2,items:[{qq:'Demo-08',roles:2,auto:2}]},
  runtime:{scheduler_running:true,headers_configured:true,encryption_configured:true,portal_configured:true,
    auto_sign_progress:{last_finished_at:now-4800,total_users:300,completed_users:300},
    jobs:['每日自动签到','签到会话保活','网页绑定同步'].map((label,i)=>({label,next_run_time:later([240,16,0.05][i])}))},
  signin:{gift:{claim_mode:'all'},notification:{enabled:true,targets}}
};
const strategy = {service_enabled:true,authors,saved_author_count:6,author_count:6,cached_author_count:6,
  readable_author_count:6,covered_author_count:6,public_source_count:6,article_count:900,
  latest_cache_sync_at:now-750,push_targets:targets,push_target_count:targets.length,job,scheduler_running:true};
window.demo = {signin,strategy,posts:[],dark:false};
window.AstrBotPluginPage = {
  ready:async()=>{},getContext:()=>({isDark:demo.dark}),onContext:cb=>demo.context=cb,
  apiGet:async (url,args)=>{
    if(demo.fail)throw Error('模拟读取失败');
    if(url==='admin/signin/bootstrap')return signin;
    if(url==='admin/strategy/bootstrap')return {...base,strategy};
    if(url==='admin/strategy/author/articles')return {name:args.name,total:1,synced_at:now,items:[{title:'蜗牛旅行手册',published_at:now-60}]};
    if(url==='admin/user'){
      const u=users.find(x=>x.qq===args.qq);
      return {...u,state_counts:u,items:Array.from({length:u.roles},(_,i)=>({
        index:i+1,info:['森林漫游者','苔原旅人','琥珀小屋','蜗牛船长'][i],
        account:'••••••',role_id:'••••',game_id:1,server:'官服',updated_at:u.last_updated,
        center_authorized:i===0,
        state:u.failed?'failed':'success',message:u.failed?'签到失败，请检查绑定信息':'签到成功，今日奖励已领取'
      }))};
    }
    throw Error(url);
  },
  apiPost:async (url,data)=>{
    demo.posts.push(url);
    await new Promise(resolve=>setTimeout(resolve,90));
    if(demo.reject)return {ok:false,message:'模拟保存失败'};
    if(url==='admin/signin/center')return {ok:true,data:{
      roles:data.action==='remove'?0:(data.token?2:1),message:'测试结果'
    }};
    if(url==='admin/signin/gift/update')signin.signin.gift=data;
    if(url==='admin/strategy/service')strategy.service_enabled=data.enabled;
    if(url==='admin/binding/sign')return {ok:true,data:{
      state:'success',message:'签到成功',gift_claimed:true,
      gift_message:'礼包已领取 3 项（签到赠礼、每日赠礼、分享有礼）'
    }};
    return {ok:true,data:{}};
  }
};
"""


class Preview(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        name = self.path.split("?")[0]
        if name == "/":
            body = b'<style>body{margin:0}iframe{width:100%;height:100%;border:none}</style><iframe name="manager" src="/index.html"></iframe>'
            mime = "text/html"
        elif name in ("/index.html", "/app.js", "/styles.css"):
            body = (ASSETS / name[1:]).read_bytes()
            mime = {".js": "text/javascript", ".css": "text/css", ".html": "text/html"}[Path(name).suffix]
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", mime + ";charset=utf-8")
        self.end_headers()
        self.wfile.write(body)


def run(page, url, out):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_default_timeout(4200)
    page.add_init_script(MOCK)
    page.goto(url)
    f = page.frame(name="manager")
    loc = f.locator
    js = f.evaluate
    loc(".user-row").first.wait_for()
    assert not js("statusBannerText.offsetWidth"), errors
    assert loc("#versionBadge").inner_text() == 'v1.18.2'
    assert loc(".user-row").count() == 300
    assert js("document.querySelectorAll('[id]').length === new Set([...document.querySelectorAll('[id]')].map(e=>e.id)).size")

    def size(width,height):
        page.set_viewport_size({"width":width,"height":height})
        js("window.scrollTo({top:0,behavior:'instant'})")

    def check():
        bad = js("""[...document.querySelectorAll('body, .user-row, .panel, .preferences, .strategy-author-card, .binding-dialog, .user-drawer, .dialog-header, .drawer-body, .strategy-push-item, .role-card, .form-grid, .stat-card, .setting-toggle, .pending-item, .toolbar, .service-bar, .page-header, .panel-tools')].filter(e=>e.clientWidth>0 && e.scrollWidth>e.clientWidth+2).map(e=>[e.className,e.clientWidth,e.scrollWidth]).slice(0,4)""")
        assert not bad, bad
        assert js("document.documentElement.scrollWidth<=innerWidth")
        assert not errors, errors

    def shot(name):
        page.mouse.move(0,0)
        page.wait_for_timeout(330)
        check()
        if out:
            page.screenshot(path=out/(name+'.png'))

    for width,height in [(1440,900),(1200,800),(1041,768),(1024,768),(768,850),(390,844),(320,740)]:
        size(width,height)
        check()
        pos = [round(loc(s).first.bounding_box()['y']) for s in ('#searchInput','#filterPills','.user-row')]
        print(width,'search, filters, first row:',pos,flush=True)
        assert pos[2]+60<height
        if width==390:
            shot('mobile')
        if width==1440:
            shot('signin')
    size(1440,900)
    loc('#themeBtn').click()
    assert js("document.documentElement.dataset.theme") == "dark"
    shot("dark")
    assert loc("body").evaluate("el=>getComputedStyle(el).backgroundColor") == "rgb(24, 26, 31)"
    assert loc("#addBindingBtn").evaluate("el=>getComputedStyle(el).backgroundColor") == "rgb(150, 188, 255)"
    size(390,844)
    shot("dark-mobile")
    loc("#strategyTab").click()
    shot("dark-strategy-mobile")
    size(1440,900)
    shot("dark-strategy")
    loc("#signinTab").click()
    loc('#themeBtn').click()
    loc('#themeBtn').click()
    js("demo.dark=true;demo.context()")
    assert js("document.documentElement.dataset.theme") == "dark"
    js("demo.dark=false;demo.context()")
    loc('.user-row').first.click()
    loc('.role-card').first.wait_for()
    assert loc('.role-card').first.locator('.role-auth-badge').inner_text() == "赠礼已授权"
    assert loc('.role-card').nth(1).locator('.role-auth-badge').count() == 0
    shot("detail")
    loc('.role-action.is-danger').first.click()
    loc('#confirmDialog').wait_for()
    page.keyboard.press("Escape")
    loc('#confirmDialog').wait_for(state="hidden")
    assert not js("demo.posts.length")
    loc('#drawerCloseBtn').click()
    loc('#userDrawer').wait_for(state='hidden')
    loc('#strategyTab').click()
    shot("strategy")
    size(390,844)
    shot("strategy-mobile")
    loc('#authorSearch').fill("每日")
    assert loc('.strategy-author-card').count()==1
    loc('.is-articles').first.click()
    loc('.article-item').wait_for()
    check()
    loc('#articlesCloseBtn').click()
    loc('#articlesDialog').wait_for(state='hidden')
    loc(".strategy-card-actions button").nth(1).click()
    loc("#strategyAuthorName").fill("日常攻略")
    loc("#strategySubmitBtn").click()
    loc("#strategyDialog").wait_for(state="hidden")
    assert js("demo.posts.at(-1)")== "admin/strategy/author/update"
    loc(".strategy-card-actions .is-danger").click()
    loc("#confirmCancelBtn").click()
    loc("#confirmDialog").wait_for(state="hidden")
    loc("#authorSearch").fill("absent")
    assert loc(".strategy-author-card").count()==0
    js("demo.strategy.authors[0].name='星光'+'W'.repeat(38); demo.strategy.push_targets[0].identifier='W'.repeat(100)")
    loc("#authorSearch").fill("")
    check()
    loc('#addStrategyPushBtn').click()
    check()
    loc('#strategyCancelBtn').click()
    loc("#strategyDialog").wait_for(state="hidden")
    loc('#strategyServiceToggle').click()
    f.wait_for_function("document.querySelector('#strategyStatJob').textContent==='已暂停'")
    loc('#strategyServiceToggle').click()
    f.wait_for_function("document.querySelector('#strategyStatJob').textContent==='运行中'")
    for width in [320,390,760,1024,1200,1440]:
        size(width,850)
        check()
    size(390,844)
    loc("#strategyTab").press("ArrowLeft")
    loc("#searchInput").fill("Demo-1281")
    assert loc(".user-row").count()==1
    loc("#attentionShortcut").click()
    assert loc(".user-row").count()==10 and loc('#statAttention').inner_text()=='30'
    assert loc("#searchInput").input_value()==""
    loc(".user-row").first.click()
    loc(".role-card").first.wait_for()
    check()
    page.keyboard.press("Escape")
    loc("#userDrawer").wait_for(state="hidden")
    loc('[data-filter="all"]').click()
    loc("#addBindingBtn").click()
    loc("#bindingSubmitBtn").click()
    loc("#bindingFormHint").wait_for()
    check()
    loc("#bindingCancelBtn").click()
    loc("#bindingDialog").wait_for(state="hidden")
    loc('#sideJump').click()
    loc("summary").first.click()
    loc("summary").last.click()
    assert loc('details[open]').count()==2
    check()
    loc("#centerQQ").fill("123456")
    loc("#centerToken").fill("synthetic-only")
    loc('[data-center="save"]').click()
    f.wait_for_function("document.querySelector('#centerResult').textContent.includes('已授权 2 个角色')")
    assert not loc('#centerToken').input_value()
    assert "测试结果" in loc('#centerResult').inner_text()
    assert loc('#centerAuto').count()==0
    assert loc('[data-center="claim"]').count()==0
    for width in [390, 1440, 320]:
        size(width, 850)
        check()
    size(390,844)
    posts_before_cancel = js("demo.posts.length")
    loc('[data-center="remove"]').click()
    loc('#confirmCancelBtn').click()
    loc('#confirmDialog').wait_for(state="hidden")
    assert js("demo.posts.length")==posts_before_cancel
    loc('[data-center="remove"]').click()
    loc('#confirmOkBtn').click()
    f.wait_for_function("document.querySelector('#centerResult').textContent.includes('暂未授权')")
    assert js("demo.posts.at(-1)")=="admin/signin/center"
    loc('#centerQQ').fill("123457")
    assert loc('#centerResult').is_hidden()
    loc('#signinGiftMode').select_option('none')
    js("demo.reject=true")
    loc('#saveSigninGiftBtn').click()
    loc('#signinGiftHint').wait_for()
    assert "模拟保存失败" in loc('#signinGiftHint').inner_text()
    js("demo.reject=false")
    loc('#saveSigninGiftBtn').click()
    f.wait_for_function("document.querySelector('#signinGiftPill').textContent==='不自动领取'")
    loc('#saveSigninNotificationBtn').click()
    f.wait_for_function("demo.posts.at(-1)==='admin/signin/notification/settings' && !document.querySelector('#saveSigninNotificationBtn').disabled")
    loc('#addSigninTargetBtn').click()
    check()
    loc('#signinPushCancelBtn').click()
    loc('#signinPushDialog').wait_for(state="hidden")
    loc('summary').last.click()
    assert loc('details[open]').count()==1
    size(1200,800)
    loc("#syncBtn").click()
    f.wait_for_function("demo.posts.at(-1)==='admin/signin/sync' && !document.querySelector('#syncBtn').disabled")
    loc('.user-row').first.click()
    loc('.role-action.is-primary').first.click()
    f.wait_for_function("demo.posts.at(-1)==='admin/binding/sign' && !document.querySelector('.role-action.is-primary')?.disabled")
    toast_text = loc('#toastLayer .toast').last.inner_text()
    assert '签到成功' in toast_text and '礼包已领取 3 项' in toast_text, toast_text
    loc('#drawerCloseBtn').click()
    loc('#userDrawer').wait_for(state='hidden')
    js("demo.signin.runtime.mutations_locked=true; demo.signin.runtime.auto_sign_progress.running=true; demo.signin.runtime.auto_sign_progress.completed_users=112")
    loc('#refreshBtn').click()
    assert loc('#addBindingBtn').is_disabled()
    loc('.user-row').first.click()
    loc('.role-action').first.wait_for()
    assert loc('.role-action:enabled').count()==0
    loc('#drawerCloseBtn').click()
    loc('#userDrawer').wait_for(state='hidden')
    js("demo.signin.users=[];demo.signin.stats={}; demo.signin.pending={};demo.strategy.authors=[]")
    loc('#refreshBtn').click()
    assert loc('.user-row').count()==0
    check()
    js("demo.fail=true")
    loc('#refreshBtn').click()
    loc('#statusBanner').wait_for()
    check()
    page.add_init_script("window.AstrBotPluginPage.apiGet=async()=>{throw new Error('mock')}")
    page.reload()
    f=page.frame(name="manager")
    f.locator('#statusBanner').wait_for()
    assert f.locator('#saveSigninGiftBtn').is_disabled()
    assert f.locator('#addBindingBtn').is_disabled()
    assert not errors,errors
    print("PASS: manager iframe, search, forms, service toggle, locks, errors, themes")

if __name__ == "__main__":
    folder = Path(sys.argv[1]) if len(sys.argv)>1 else None
    if folder:
        folder.mkdir(parents=True,exist_ok=True)
    with ThreadingHTTPServer(("127.0.0.1",0),Preview) as server, sync_playwright() as p:
        threading.Thread(target=server.serve_forever,daemon=True).start()
        browser = p.chromium.launch(channel="msedge")
        try:
            run(browser.new_page(device_scale_factor=1.5),f"http://127.0.0.1:{server.server_port}/",folder)
        finally:
            browser.close()
            server.shutdown()
