import base64
import re
import os
import time
import threading
from urllib.parse import urljoin
import requests
from datetime import datetime, timedelta
import pytz
from typing import Any, List, Dict, Tuple, Optional
from app.core.event import eventmanager, Event
from app.schemas.types import EventType, MessageChannel, NotificationType
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from app.log import logger
from app.plugins import _PluginBase
from app.core.config import settings
from app.helper.cookiecloud import CookieCloudHelper
# 本地改造（2026-09-20）：接入 MP 新版「插件输入会话」接口。
# 背景：MP 开启 AI_AGENT_GLOBAL 后，普通文本消息会优先被 AI Agent 接管，
#       老插件依赖的 EventType.UserMessage 事件根本不会派发 ⇒ 验证码收不到。
#       新接口 plugin_input_interaction_manager 优先级高于 AI Agent，
#       插件注册后，MP 会把「下一条文本」以 MessageAction 事件定向投递给本插件。
# V3（2026-11-08 by WorkBuddy）：交互管理器迁到 app.application.messaging.plugin，
# V2 路径经 compat 映射后缺该符号会抛 ImportError，此处双兼容（V2 行为不变）。
try:
    from app.helper.interaction import plugin_input_interaction_manager
except ImportError:
    from app.application.messaging.plugin import plugin_input_interaction_manager

from playwright.sync_api import sync_playwright

class WeWorkIPPW(_PluginBase):
    # 插件名称
    plugin_name = "企微配置IPpw版"
    # 插件描述
    plugin_desc = "!!docker用户用这个版本!!定时获取最新动态公网IP，配置到企业微信应用的可信IP列表里。"
    # 插件图标
    plugin_icon = "https://github.com/suraxiuxiu/MoviePilot-Plugins/blob/main/icons/micon.png?raw=true"
    # 插件版本（本地改造：4.1.4，适配 MP 新版 AI Agent；含登录失败退避+降噪+上限+扫码防误杀+IP检测补timeout+修复:ro挂载下QR.png写入只读目录失败）
    plugin_version = "4.1.4"
    # 插件作者
    plugin_author = "suraxiuxiu"
    # 作者主页
    author_url = "https://github.com/suraxiuxiu/MoviePilot-Plugins"
    # 插件配置项ID前缀
    plugin_config_prefix = "weworkippw_"
    # 加载顺序
    plugin_order = 20
    # 可使用的用户级别
    auth_level = 2

    script_path = os.path.abspath(__file__)
    script_dir = os.path.dirname(script_path)
    # 本地改造 4.1.4：插件目录在 v3 下为 :ro 只读挂载，临时二维码改写到 /tmp
    qr_path = os.path.join('/tmp', 'weworkippw_QR.png')
    try:
        if os.path.exists(qr_path):
            os.remove(qr_path)
    except OSError:
        pass
    #匹配ip地址的正则
    _ip_pattern = r'\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b'
    #获取ip地址的网址列表
    _ip_urls = ["https://ip.3322.net", "https://ddns.oray.com/checkip", "https://myip.ipip.net", "https://api.ipify.org"]
    # 本地改造 4.1.3：IP 检测单 URL 超时（秒）。设了之后首个 URL 挂死会自动 fallback 到下一个
    _ip_request_timeout = 5
    #当前ip地址
    _current_ip_address = '192.168.1.1'
    #企业微信应用管理地址
    _wechatUrl=f'https://work.weixin.qq.com/wework_admin/frame#/apps/modApiApp/00000000000'
    _urls = []
    #登录cookie
    _cookie_header = ""
    # 从CookieCloud或内置登录获取的cookie
    _cookie_from_CC = ""
    # 发送二维码给指定成员,为空则发送给全部成员
    _qr_send_users = ""
    #覆盖已填写的IP,设置FALSE则添加新IP到已有IP列表里
    _overwrite = True

    #使用CookieCloud开关
    _use_cookiecloud = True
    #cookie有效检测
    _cookie_valid = False
    #IP更改成功状态,防止检测IP改动但cookie失效的时候_current_ip_address已经更新成新IP导致后面刷新cookie也没有更改企微IP
    _ip_changed = False
    # 刷新cookie间隔时间,默认5分钟,太久会导致cookie失效
    _refresh_cron = "*/5 * * * *"
    # 状态通知时间 
    _status_cron = "0 * * * *"
    #检测IP时间
    _check_cron = "*/11 * * * *"
    _enabled = False
    _onlyonce = False
    _cookiecloud = CookieCloudHelper()
    _code = 0
    _pattern = r"^#\d{6}$"
    # 本地改造（2026-09-20）：验证码输入会话的 request_id。
    # 进入验证流程时注册「插件输入会话」，等待用户回复验证码；
    # 收到 MessageAction 事件后据此判断是否为本插件的会话。
    _input_session_id = None
    # 支持 qr_send_users 配置多个用户时，逐个注册会话
    _input_session_ids = []
    #cookie失效后定时唤起登录  如果关闭则手动调用登录
    _schedule_login = False
    # 本地改造（2026-09-20）：登录失败退避 + 通知降噪 + 重试上限
    # 背景：原逻辑 cookie 失效后会「失败 → 5 秒后立即重试 → 再失败」无限循环，
    #       每轮（约3分钟）发「开始登录 + 二维码 + 登录失败」三条消息 ⇒ 消息轰炸。
    # 策略：失败次数越多、重试间隔越长（指数退避，封顶 30 分钟）；
    #       同一失败周期内只在首轮发通知；连续失败达上限则暂停自动登录，改为手动触发。
    _login_fail_count = 0          # 当前连续登录失败次数
    _login_cycle_notified = False  # 本次失败周期是否已发过通知（降噪用）
    # 退避阶梯（秒）：首次失败后 5s 快速重试一次，之后 1m/5m/15m/30m 递增，封顶 30 分钟
    _login_backoff_steps = [5, 60, 300, 900, 1800]
    _login_max_retry = 10          # 连续失败达此数则暂停自动登录
    # 本地改造（2026-09-20）：登录是否正在执行中。
    # ⚠️ 不能靠 wwlogin job 是否存在判断——APScheduler 的 date job 一旦开始执行就会被移除，
    #    导致 refresh_cookie（每5分钟）误判"没有登录任务"而重复触发登录。
    _login_running = False
    # 本地改造（2026-09-20）：插件停止标志。stop_service 时置 True，
    # login() 的等待循环据此提前退出，避免 stop_service 的 scheduler.shutdown() 被长时间阻塞。
    _stop_flag = False
    # 本地改造（2026-10-07）：是否处于扫码等待窗口（防 stop_service 误杀）
    _awaiting_scan = False
    # 本地改造（2026-10-07）：是否有延迟的 stop_service 请求
    _pending_stop = False
    _driver = None
    _refresh_lock = threading.Lock()
    # 定时器
    _scheduler: Optional[BackgroundScheduler] = None

    def init_plugin(self, config: dict = None):
        # 清空配置
        self._wechatUrl = ''
        self._cookie_header = ""
        self._qr_send_users = ""
        self._cookie_from_CC = ""
        self._overwrite = True
        self._use_cookiecloud = True
        self._cookie_valid = False
        self._ip_changed = True
        self._urls = []
        # 本地改造（2026-09-20）：重置登录失败退避状态（类属性不随实例重置，需显式清零）
        self._reset_login_backoff()
        self._clear_code_input_session()
        self._stop_flag = False
        # 本地改造（2026-10-07）：重置扫码等待/延迟停止标志
        self._awaiting_scan = False
        self._pending_stop = False
        if config:
            self._enabled = config.get("enabled")
            self._check_cron = config.get("cron")
            self._status_cron = config.get("status_cron")
            self._onlyonce = config.get("onlyonce")
            self._wechatUrl = config.get("wechatUrl")
            self._cookie_header = config.get("cookie_header")
            self._qr_send_users = config.get("qr_send_users")
            self._cookie_from_CC = config.get("cookie_from_CC")
            self._overwrite = config.get("overwrite")
            self._current_ip_address = config.get("current_ip_address")
            self._use_cookiecloud = config.get("use_cookiecloud")
            self._schedule_login = config.get("schedule_login")
            self._cookie_valid = config.get("cookie_valid")
            self._ip_changed = config.get("ip_changed")
        self._urls = self._wechatUrl.split(',')
        if self._ip_changed == None:
            self._ip_changed = True
        if self._cookie_valid == None:
            self._cookie_valid = False
        if self._use_cookiecloud == None:
            self._use_cookiecloud = True
        if self._overwrite == None:
            self._overwrite = True
        if self._schedule_login == None:
            self._schedule_login = False
        if self._status_cron == None:
            self._status_cron = "0 * * * *"
        if self._check_cron == None:
           self._check_cron = "*/11 * * * *"
        # 停止现有任务
        self.stop_service()

        if self._enabled or self._onlyonce:
            # 定时服务
            self._scheduler = BackgroundScheduler(timezone=settings.TZ)       
            # 运行一次定时服务
            if self._onlyonce:
                logger.info("立即检测公网IP")
                self._scheduler.add_job(
                    func=self.check,
                    trigger="date",
                    run_date=datetime.now(tz=pytz.timezone(settings.TZ))
                    + timedelta(seconds=3),
                    name="检测公网IP",
                )
                # 关闭一次性开关
                self._onlyonce = False

            self.create_refresh_job()
            if not self._cookie_valid:
                    self._scheduler.add_job(
                        func=self.refresh_cookie,
                        trigger="date",
                        run_date=datetime.now(tz=pytz.timezone(settings.TZ))
                        + timedelta(seconds=1),
                        name="插件初始化检测到缓存失效"
                    )

            if not self._schedule_login:
                self._scheduler.add_job(
                            func=self.send_cookie_status,
                            trigger=CronTrigger.from_crontab(self._status_cron),
                            name="cookie失效通知",
                            id="send_status"
                        )
                if not self._cookie_valid:
                    self._scheduler.add_job(
                    func=self.send_cookie_status,
                    trigger="date",
                    run_date=datetime.now(tz=pytz.timezone(settings.TZ))
                    + timedelta(seconds=3),
                    name="初始化检测失效通知",
                )
            # 启动任务
            if self._scheduler.get_jobs():
                self._scheduler.print_jobs()
                self._scheduler.start()
        #self.refresh_cookie()
        self.__update_config()

    @eventmanager.register(EventType.PluginAction)
    def check(self, event: Event = None):
        """
        检测函数
        """
        if not self._enabled:
            logger.error("插件未开启")
            return

        if event:
            event_data = event.event_data
            if not event_data or event_data.get("action") != "weworkippw":
                return
            logger.info("收到命令，开始检测公网IP ...")
            self.post_message(channel=event.event_data.get("channel"),
                              title="开始检测公网IP ...",
                              userid=event.event_data.get("user"))

        logger.info("开始检测公网IP")
        if self.CheckIP():
            self.ChangeIP()
            self.__update_config()

        logger.info("检测公网IP完毕")
        if event:
            self.post_message(channel=event.event_data.get("channel"),
                              title="检测公网IP完毕",
                              userid=event.event_data.get("user"))
        
    def CheckIP(self):
        if not self._cookie_valid:
            logger.error("cookie以过期,跳过IP检测")
            return False
        if not self._ip_changed:  # 上次IP变更没有改动到企微 再次请求该IP
            return True
        for url in self._ip_urls:
            ip_address = self.get_ip_from_url(url)
            if ip_address != "获取IP失败":
                logger.info(f"IP获取成功: {url}: {ip_address}")
                break
            else:
                logger.error(f"请求网址失败: {url}")
        if ip_address == "获取IP失败":
            logger.error("获取IP失败") 
            return False      
        if ip_address != self._current_ip_address:
            logger.info("检测到IP变化")
            self._current_ip_address = ip_address
            self._ip_changed = False
            return True
        else:
            # logger.info("公网IP未变化")
            return False

    def get_ip_from_url(self, url):
        try:
            # 发送 GET 请求（本地改造 4.1.3：补 timeout，避免 URL 挂死把整轮 IP 检测拖到十几分钟）
            response = requests.get(url, timeout=self._ip_request_timeout)

            # 检查响应状态码是否为 200
            if response.status_code == 200:
                # 解析响应 JSON 数据并获取 IP 地址
                ip_address = re.search(self._ip_pattern, response.text)
                if ip_address:
                    return ip_address.group()
                else:
                    return "获取IP失败"
            else:
                return "获取IP失败"
        except Exception as e:
            logger.warning(f"{url}获取IP失败,Error: {e}")
            return "获取IP失败"
            
    def ChangeIP(self):
        logger.info("开始请求企业微信管理更改可信IP")
        if not self.check_connect():
            logger.error("网络连接失败,跳过本次更改IP")
            return
        try:    
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context()
                cookie = self.get_cookie()
                if cookie == '':
                    logger.error('cookie为空,请检查CC配置和插件手动填写项')
                    browser.close()
                    self._cookie_valid = False
                    return
                context.add_cookies(cookie)
                page = context.new_page()
                page.goto(self._urls[0])
                time.sleep(1)
                login = page.locator('.login_stage_title_text')
                # 检查登录元素是否可见
                if login.is_visible():
                    logger.info("cookie失效,请重新获取")
                    self._cookie_valid = False
                    browser.close()
                    return
                else:
                    logger.info("加载企微管理界面成功")
                    self._cookie_valid = True
                for index, url in enumerate(self._urls):           
                    logger.info(f"正在更改第{index+1}个应用的可信IP")
                    page.goto(url)
                    page.wait_for_selector('div.app_card_operate.js_show_ipConfig_dialog')
                    page.locator('div.app_card_operate.js_show_ipConfig_dialog').click()
                    page.wait_for_selector('textarea.js_ipConfig_textarea')
                    input_area = page.locator('textarea.js_ipConfig_textarea')
                    confirm = page.locator('.js_ipConfig_confirmBtn')
                    existing_ip = input_area.input_value()
                    if self._overwrite:
                        input_area.fill(self._current_ip_address)
                    else:
                        input_area.fill(f'{existing_ip};{self._current_ip_address}')
                    confirm.click()
                    time.sleep(1)
                    logger.info(f"更改第{index+1}个应用的可信IP成功")
                self._ip_changed = True
                browser.close() 
        except Exception as e:
            logger.error(f"更改可信IP失败:{e}")
    
    def refresh_cookie(self,_login=True):
        # 本地改造（2026-09-20）：定时刷新（_login=True）时若登录流程正在执行，直接跳过，
        # 避免与登录的 Playwright 实例冲突/抢资源（login 内部以 _login=False 调用，不受此限）
        if _login and self._login_running:
            logger.info("登录流程正在执行，跳过本次定时刷新")
            return
        if not self._refresh_lock.acquire(blocking=False):
            logger.info("另一个刷新任务正在运行，跳过")
            return
        try:
            if not self.check_connect():
                logger.error("网络连接失败,请检查网络配置")
                return
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                context = browser.new_context()
                cookie = self.get_cookie()
                if cookie == '' or cookie == ['']:
                    logger.error('cookie为空,请检查CC配置和插件手动填写项')
                    browser.close()
                    self._cookie_valid = False
                    # 本地改造（2026-09-20）：已暂停自动登录（连续失败达上限）则不再自动重登；
                    # 否则仅在「当前没有登录正在执行/排队」时按退避延迟触发一次
                    # （靠 _login_running 标志 + wwlogin job id 双重去重）
                    if (self._schedule_login
                            and self._login_fail_count < self._login_max_retry
                            and _login
                            and not self._login_running
                            and not self._scheduler.get_job("wwlogin")):
                        self.create_login_job(delay=self._next_login_delay())
                    return
                context.add_cookies(cookie)
                page = context.new_page()
                page.goto(self._urls[0])
                time.sleep(2)
                login = page.locator('.login_stage_title_text')
            # 检查登录元素是否可见
                if login.is_visible():
                    logger.info("cookie失效,请重新获取")
                    self._cookie_valid = False
                    # 本地改造（2026-09-20）：同上，按退避延迟触发且不重复
                    if (self._schedule_login
                            and self._login_fail_count < self._login_max_retry
                            and _login
                            and not self._login_running
                            and not self._scheduler.get_job("wwlogin")):
                        self.create_login_job(delay=self._next_login_delay())
                    else:
                        pass
                else:
                    logger.info("cookie有效校验成功")
                    self._cookie_valid = True
                    # 本地改造（2026-09-20）：cookie 恢复有效，重置失败退避计数
                    self._reset_login_backoff()
                    # 本地改造（2026-09-20）：cookie 已恢复，清理可能残留的「待命输入会话」
                    # （暂停自动登录时注册了 24h 待命会话；若不清理会持续拦截用户消息）
                    if self._input_session_ids:
                        self._clear_code_input_session()
                browser.close()
            self.__update_config()
        except Exception as e:
                logger.error(f"cookie校验失败:{e}") 
                if "Timeout" in str(e):
                    logger.info("检测可能连接超时,跳过本次刷新") 
                else:
                    self._cookie_valid = False
                self.__update_config()   
        finally:
            if self._refresh_lock.locked():
                self._refresh_lock.release()
    
    def parse_cookie_header(self,cookie_header):
        try:
            cookies = []
            for cookie in cookie_header.split(';'):
                name, value = cookie.strip().split('=', 1)
                cookies.append({
                    'name': name,
                    'value': value,
                    'domain': '.work.weixin.qq.com',
                    'path': '/'
                })
            return cookies
        except Exception as e:
            logger.error(f"cookie转换失败,可能格式错误:{e}") 
            logger.error(f"当前cookie:{cookie_header}") 
            self._cookie_valid = False
            return ''
    
    def get_cookie(self):
        cookie_header = ''
        try:
            if self._cookie_valid:
                return self._cookie_from_CC
            # 本地改造（2026-10-08）：数据库损坏重建后，cookie_valid 被重置
            # 为 False，但 cookie_from_CC 数据其实完整保留（systemconfig 表
            # 逐行拷贝 + 关键表回灌保护）。原逻辑此时直接去 CookieCloud 拉取——
            # 而 CookieCloud 里通常只有企微非登录 cookie（没有 wwrtx.sid/vst
            # 等登录态）-> 拉不到登录 cookie -> cookie_header 为空 -> 判 cookie
            # 失效 -> 触发自动登录（发扫码通知）。但已保存的 cookie 很可能
            # 还有效，只是需要一次实际访问校验。故：_cookie_from_CC 非空时，
            # 优先返回它，让 refresh_cookie 用它访问企微首页做校验——
            # 有效则自动恢复 _cookie_valid=True（无需重新扫码），
            # 真失效才走自动登录。这也让数据库修复后企微登录态能自动恢复。
            if isinstance(self._cookie_from_CC, list) and self._cookie_from_CC:
                logger.info("cookie_valid=False 但已保存cookie非空，优先用其校验有效性（数据库重建后自动恢复）")
                return self._cookie_from_CC
            if self._use_cookiecloud:
                logger.info("尝试从CookieCloud同步企微cookie ...")
                cookies, msg = self._cookiecloud.download()
                if not cookies:
                    logger.error(f"CookieCloud获取cookie失败,将使用手动配置cookie,失败原因：{msg}")
                    cookie_header = self._cookie_header
                else:
                    for domain, cookie in cookies.items():
                        if domain == ".work.weixin.qq.com":
                            cookie_header = cookie
                            break
                    if cookie_header == '':
                        cookie_header = self._cookie_header
            else:                
                cookie_header = self._cookie_header
            if cookie_header == '' or cookie_header == None:
                logger.error("未获取到任何cookie")
                return ''
            cookie = self.parse_cookie_header(cookie_header)
            if cookie == '':
                return ''
            self._cookie_from_CC = cookie
            self.__update_config()
            return cookie
        except Exception as e:
                logger.error(f"获取cookie失败:{e}") 
                return cookie_header

    def login(self):
        # 本地改造（2026-09-20）：防重入——若已有登录在执行，直接跳过
        # （refresh_cookie 每 5 分钟跑一次，若登录正等扫码，不能再起一个）
        if self._login_running:
            logger.info("已有登录流程正在执行，跳过本次登录")
            return
        self._login_running = True
        # 本地改造（2026-10-07）：登录开始时重置 _stop_flag
        # （reload 时 stop() 可能已置 True，但 job 在 stop 之后才执行，
        #  不重置会导致登录循环立即退出）
        self._stop_flag = False
        try:
            self._login_inner()
        finally:
            self._login_running = False

    def _login_inner(self):
        # 本地改造（2026-09-20）：先检查缓存，有效则静默返回，避免发无意义的「开始登录」通知
        logger.info("进行一次缓存检测")
        self.refresh_cookie(_login = False)
        if self._cookie_valid:
            logger.info("已使用其他有效缓存,跳过登录")
            if not self._scheduler.get_job("refresh_cookie"):
                self.create_refresh_job()
            if self._scheduler.get_job("wwlogin"):
                self._scheduler.remove_job("wwlogin")
            return
        logger.info("开始登录企业微信")
        self.post_message(channel=MessageChannel.Wechat,mtype=NotificationType.Plugin,title = "开始登录企业微信",userid=self._qr_send_users)
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                self._driver = browser
                context = browser.new_context()
                try:
                    page = context.new_page()
                    page.goto(self._urls[0])
                    iframe_element = page.frame_locator('iframe[src*="login_qrcode"]')
                    qr_img_element = iframe_element.locator('.qrcode_login_img')
                    qr_img_element.wait_for(state="visible", timeout=180000)
                    qr_img_relative_url = qr_img_element.get_attribute('src')
                    base_url = page.url
                    absolute_url = urljoin(base_url, qr_img_relative_url)
                    self.post_message(channel=MessageChannel.Wechat,mtype=NotificationType.Plugin,title = "点击扫描二维码登录企业微信",image=absolute_url,link=absolute_url,userid=self._qr_send_users)
                    response = requests.get(absolute_url, timeout=30)
                    if response.status_code == 200:
                        try:
                            with open(self.qr_path, "wb") as file:
                                file.write(response.content)
                            logger.info("打开插件详情扫描二维码登录企业微信")
                        except Exception as qr_err:
                            logger.warning(f"保存二维码图片失败（不影响微信扫码）: {qr_err}")
                    else:
                        logger.info("无法下载二维码图片：", response.status_code)
                    # 本地改造（2026-10-07）：标记进入扫码等待窗口
                    self._awaiting_scan = True
                    try:
                        new_url = False
                        def on_new_url(frame):
                            if 'work.weixin.qq.com' in frame.url:
                                nonlocal new_url
                                new_url = True
                        page.on('framenavigated', on_new_url)
                        wait_time = 0
                        while not new_url:
                            # 本地改造（2026-09-20）：插件停止时提前退出，避免阻塞重载
                            # 本地改造（2026-10-07）：如果 _pending_stop=True，
                            # 说明 stop_service 是延迟停止请求（登录进行中），
                            # 此时 _stop_flag 可能被并发置位，应忽略。
                            # 双保险：_stop_flag 为 True 时延迟 2 秒再确认，
                            # 给 stop_service 的 _pending_stop 置位留时间（消除竞态）。
                            if self._stop_flag and not getattr(self, "_pending_stop", False):
                                page.wait_for_timeout(2000)
                                if self._stop_flag and not getattr(self, "_pending_stop", False):
                                    raise ValueError("插件停止,终止登录")
                            page.wait_for_timeout(1000)
                            wait_time += 1
                            if wait_time > 180:
                                raise ValueError("等待扫描超时")
                        if 'mobile_confirm' in page.url:
                            new_url = False
                            self.post_message(channel=MessageChannel.Wechat,mtype=NotificationType.Plugin,title = "检测到登录验证，请以 #123456 的格式回复验证码，两分钟后超时",userid=self._qr_send_users)
                            logger.info("检测到登录验证，进入验证流程")
                            # 本地改造（2026-09-20）：注册「插件输入会话」。
                            # MP 开启 AI_AGENT_GLOBAL 时，普通文本会先进 AI Agent，
                            # 导致 UserMessage 事件不派发、插件收不到验证码；
                            # 该会话的优先级高于 AI Agent，能把下一条文本定向投给本插件。
                            self._register_code_input_session()
                            wait_code_time = 0
                            while 'mobile_confirm' in page.url:
                                self._code = 0
                                wait_time = 0
                                while self._code == 0:
                                    time.sleep(2)
                                    wait_code_time += 2
                                    # 本地改造（2026-09-20）：插件停止时提前退出
                                    # 本地改造（2026-10-07）：延迟停止请求忽略
                                    # 双保险：延迟 2 秒再确认（消除竞态）
                                    if self._stop_flag and not getattr(self, "_pending_stop", False):
                                        time.sleep(2)
                                        if self._stop_flag and not getattr(self, "_pending_stop", False):
                                            raise ValueError("插件停止,终止登录")
                                    if wait_code_time > 120:
                                        raise ValueError("验证超时,终止本次登录")
                                input_element = page.locator('.inner_input')
                                input_element.type(self._code)
                                while not new_url:
                                    page.wait_for_timeout(1000)
                                    wait_time += 1
                                    if wait_time > 5:
                                        break                          
                                if 'mobile_confirm' in page.url:
                                    self.post_message(channel=MessageChannel.Wechat,mtype=NotificationType.Plugin,title = "登录失败,请检查验证码并重新发送",userid=self._qr_send_users)
                                    logger.info("登录失败,请检查验证码并重新发送")
                            # 本地改造（2026-09-20）：离开验证页后清理输入会话，避免继续拦截用户消息
                            self._clear_code_input_session()
                        cookies = context.cookies()
                        cookies2 = ';'.join([f"{cookie['name']}={cookie['value']}" for cookie in cookies])
                        self._cookie_from_CC = self.parse_cookie_header(cookies2)
                        self._cookie_valid = True
                        # 本地改造（2026-09-20）：登录成功，重置失败退避计数与降噪标记
                        self._reset_login_backoff()
                        self._awaiting_scan = False
                        # 本地改造（2026-10-07）：登录结束后，若有延迟停止请求，补置 _stop_flag
                        if getattr(self, "_pending_stop", False):
                            logger.warning("登录成功，补置 _stop_flag")
                            self._stop_flag = True
                            self._pending_stop = False
                        self.post_message(channel=MessageChannel.Wechat,mtype=NotificationType.Plugin,title = "登录企业微信成功",userid=self._qr_send_users)
                        logger.info("登录企业微信成功")
                        if not self._scheduler.get_job("refresh_cookie"):
                            self.create_refresh_job()
                        if self._scheduler.get_job("wwlogin"):
                            self._scheduler.remove_job("wwlogin")
                    except Exception as e:
                        logger.error(f"登录超时:{e}")
                        # 本地改造（2026-09-20）：异常退出时清理输入会话
                        self._clear_code_input_session()
                        self._awaiting_scan = False
                        # 本地改造（2026-10-07）：登录结束后，若有延迟停止请求，补置 _stop_flag
                        if getattr(self, "_pending_stop", False):
                            logger.warning("登录失败，补置 _stop_flag")
                            self._stop_flag = True
                            self._pending_stop = False
                        self.login_fail()
                except Exception as e:
                    logger.error(f"登录失败:{e}")
                    self._clear_code_input_session()
                    self._awaiting_scan = False
                    self.login_fail()
                browser.close()
                self._driver = None
            self.__update_config()
            try:
                if os.path.exists(self.qr_path):
                    os.remove(self.qr_path)
            except OSError:
                pass
        except Exception as e:
                logger.error(f"登录失败:{e}")
                self._clear_code_input_session()
                self.login_fail()
    
    def create_refresh_job(self):
        logger.info("创建定时刷新企业微信缓存任务")
        try:
                self._scheduler.add_job(
                    func=self.refresh_cookie,
                    trigger=CronTrigger.from_crontab(self._refresh_cron),
                    name="延续企业微信cookie有效时间",
                    id="refresh_cookie"
                )
        except Exception as err:
                logger.error(f"定时刷新企业微信缓存任务配置错误：{err}")
                self.systemmessage.put(f"定时刷新企业微信缓存任务配置错误：{err}")
        
    def create_login_job(self, delay: int = 5):
        """
        唤起企业微信登录任务。
        本地改造（2026-09-20）：新增 delay 参数（秒），用于失败退避后的延迟重试。
        本地改造（2026-09-20）：恢复 job id="wwlogin"，并在创建前移除同名旧任务，
        避免重复触发叠加（refresh_cookie 靠该 id 判断是否已有登录任务在排队）。
        """
        logger.info(f"唤起企业微信登录任务（{delay}s 后）")
        try:
                # 先移除同名旧任务，避免叠加多个登录 job
                if self._scheduler.get_job("wwlogin"):
                    self._scheduler.remove_job("wwlogin")
                self._scheduler.add_job(
                    func=self.login,
                    trigger="date",
                    run_date=datetime.now(tz=pytz.timezone(settings.TZ))
                    + timedelta(seconds=delay),
                    name="唤起企业微信登录",
                    id="wwlogin",
                )
        except Exception as err:
                logger.error(f"定时唤起企业登录任务配置错误：{err}")
                self.systemmessage.put(f"定时唤起企业登录配置错误：{err}")

    def login_fail(self):
        """
        登录失败处理（本地改造 2026-09-20：退避 + 降噪 + 上限）。
        原逻辑：失败后固定 5 秒重试，无限循环且每轮都发通知 ⇒ 消息轰炸。
        现逻辑：
          - 失败次数 +1，按退避阶梯计算下次重试延迟（1m/5m/15m/30m 封顶）；
          - 同一失败周期内只发首条「登录失败」通知，后续静默（降噪）；
          - 连续失败达 _login_max_retry 则暂停自动登录，提示手动触发。
        """
        self._cookie_valid = False
        self._login_fail_count += 1

        # 达重试上限：暂停自动登录，改为手动触发（保留"随时可登录"）
        if self._schedule_login and self._login_fail_count >= self._login_max_retry:
            logger.warning(f"企业微信自动登录已连续失败 {self._login_fail_count} 次，暂停自动重试")
            self.post_message(
                channel=MessageChannel.Wechat, mtype=NotificationType.Plugin,
                title="企业微信自动登录已暂停",
                text=(f"已连续失败 {self._login_fail_count} 次，为免打扰已暂停自动重试。\n"
                      f"需要登录时请回复\n#登录企业微信"),
                userid=self._qr_send_users,
            )
            # 注册长期待命输入会话，让用户随时能回复 #登录企业微信 手动触发
            # （AI Agent 全局开启时普通文本会被 Agent 抢走，必须靠该会话接住）
            self._register_code_input_session(timeout_seconds=86400)
            # 恢复定时刷新检查（若之前被移除），以便 cookie 恢复后能自动识别
            if not self._scheduler.get_job("refresh_cookie"):
                self.create_refresh_job()
            return

        if self._schedule_login:
            # 计算退避延迟（统一走 _next_login_delay）
            delay = self._next_login_delay()
            # 通知文案：不足 1 分钟用秒，否则用分钟
            delay_desc = f"{delay} 秒" if delay < 60 else f"约 {delay // 60} 分钟"
            # 降噪：只在本次失败周期首轮发通知
            if not self._login_cycle_notified:
                self.post_message(
                    channel=MessageChannel.Wechat, mtype=NotificationType.Plugin,
                    title="登录失败",
                    text=f"已开启自动登录，将于 {delay_desc}后重试。\n如需立即登录请回复\n#登录企业微信",
                    userid=self._qr_send_users,
                )
                self._login_cycle_notified = True
            else:
                logger.info(f"登录失败第 {self._login_fail_count} 次（静默，退避 {delay}s 后重试）")
            self.create_login_job(delay=delay)
        else:
            self.post_message(channel=MessageChannel.Wechat,mtype=NotificationType.Plugin,title = "登录失败",text = "如需再次登录，请回复\n#登录企业微信",userid=self._qr_send_users)

    def _reset_login_backoff(self):
        """本地改造（2026-09-20）：登录成功后重置失败计数与降噪标记。"""
        self._login_fail_count = 0
        self._login_cycle_notified = False

    def _next_login_delay(self) -> int:
        """
        本地改造（2026-09-20）：计算下一次登录重试的退避延迟（秒）。
        按当前失败次数取退避阶梯，封顶 30 分钟。供 refresh_cookie 与 login_fail 统一使用。
        """
        idx = min(max(self._login_fail_count, 1) - 1, len(self._login_backoff_steps) - 1)
        return self._login_backoff_steps[idx]
            
    def check_connect(self):
        try:
            response = requests.get(self._urls[0], timeout=10)
            if response.status_code == 200:
                return True
            else:
                return False
        except requests.exceptions.RequestException as e:
            logger.error(f"连接失败: {e}")
            return False
                
    def __update_config(self):
        """
        更新配置
        """
        self.update_config(
            {
                "enabled": self._enabled,
                "onlyonce": self._onlyonce,
                "cron": self._check_cron,
                "wechatUrl": self._wechatUrl,
                "cookie_header": self._cookie_header,
                "qr_send_users": self._qr_send_users,
                "cookie_from_CC": self._cookie_from_CC,
                "overwrite": self._overwrite,
                "current_ip_address": self._current_ip_address,
                "use_cookiecloud": self._use_cookiecloud,
                "cookie_valid": self._cookie_valid,
                "ip_changed": self._ip_changed,
                "schedule_login": self._schedule_login,
                "status_cron":self._status_cron
            }
        )

    @eventmanager.register(EventType.UserMessage)
    def receive_message(self, event: Event):
        if not self._enabled:
            return
        text = event.event_data.get("text")
        if re.match(self._pattern, text):
            self._code = text[1:]
            logger.info(f"从MP应用收到验证码：{self._code}")
            return
        if text == "#登录企业微信":
            if self._cookie_valid:
                self.post_message(channel=MessageChannel.Wechat,mtype=NotificationType.Plugin,title = "缓存有效，无需登录",userid=self._qr_send_users)
                return
            # 本地改造（2026-09-20）：手动触发登录视为新周期，重置退避计数
            self._reset_login_backoff()
            self._scheduler.add_job(
                    func=self.login,
                    trigger="date",
                    run_date=datetime.now(tz=pytz.timezone(settings.TZ))
                    + timedelta(seconds=3),
                    name="登录企业微信",
                )

    # 本地改造（2026-09-20）：新增 MessageAction 处理器，接收「插件输入会话」的定向投递。
    # MP 开启 AI_AGENT_GLOBAL 时 UserMessage 事件不派发，验证码/登录命令只能从这里进来。
    # 载荷：text = "plugin_input|<request_id>"，真实用户输入在 input_text 字段。
    @eventmanager.register(EventType.MessageAction)
    def handle_message_action(self, event: Event):
        """处理插件输入会话派发的消息（验证码 / 登录命令）。"""
        if not self._enabled:
            return
        data = event.event_data or {}
        # 只处理本插件注册的输入会话事件（MP 已按类名定向投递，这里再校验一次）
        if not str(data.get("text", "")).startswith("plugin_input|"):
            return
        if data.get("plugin_id") != self.__class__.__name__:
            return
        # 会话 id 必须与本次登录注册的一致，避免串台
        if self._input_session_ids and data.get("input_session_id") not in self._input_session_ids:
            logger.info(f"忽略非本次登录会话的输入：{data.get('input_session_id')}")
            return
        input_text = (data.get("input_text") or "").strip()

        # 情形一：用户回复登录命令（用于暂停自动登录后的手动触发）
        if input_text == "#登录企业微信":
            logger.info("从插件输入会话收到登录命令")
            if self._cookie_valid:
                self.post_message(channel=MessageChannel.Wechat, mtype=NotificationType.Plugin,
                                  title="缓存有效，无需登录", userid=self._qr_send_users)
                self._register_code_input_session()  # 保持待命
                return
            self._reset_login_backoff()
            self._clear_code_input_session()
            self._scheduler.add_job(
                func=self.login,
                trigger="date",
                run_date=datetime.now(tz=pytz.timezone(settings.TZ)) + timedelta(seconds=3),
                name="登录企业微信",
            )
            return

        # 情形二：验证码
        if re.match(self._pattern, input_text):
            self._code = input_text[1:]
            logger.info(f"从插件输入会话收到验证码：{self._code}")
            # MP 的 consume_by_user 是「消费即删除」，收到一次输入后会话即失效，
            # 因此这里重新注册，保证验证码错误、需要重发时仍能收到下一条。
            self._register_code_input_session()
        else:
            # 非验证码格式的输入：提示用户，并重新注册会话继续等待
            logger.info(f"插件输入会话收到非验证码内容：{input_text}")
            self.post_message(channel=MessageChannel.Wechat,mtype=NotificationType.Plugin,
                              title="请以 #123456 的格式回复验证码",userid=self._qr_send_users)
            self._register_code_input_session()

    def _register_code_input_session(self, timeout_seconds: int = 120):
        """
        本地改造（2026-09-20）：注册/刷新「插件输入会话」。
        MP 开启 AI_AGENT_GLOBAL 时，普通文本优先被 AI Agent 接管，
        UserMessage 事件不派发；该会话优先级更高，可把下一条文本定向投给本插件。
        plugin_id 必须用「类名」（MP 定向派发按类名匹配）。

        ⚠️ 会话按 user_id 精确匹配（MP 内部 _keys_overlap 要求 user_id 相等，无通配），
        所以必须用「真实发送消息的用户 ID」注册。这里取 qr_send_users：
        - 配置了具体用户 → 逐个注册；
        - 为空（推送给全体）→ 无法预知是谁发消息，保留旧 UserMessage 方式兜底。

        :param timeout_seconds: 会话有效期（验证码场景 120s；待命等待登录命令场景可设长）
        """
        users = [u.strip() for u in str(self._qr_send_users or "").split(",") if u.strip()]
        if not users:
            # 未配置具体用户：无法注册定向会话，退化为旧方式（依赖 UserMessage 事件）
            self._input_session_id = None
            logger.warning("qr_send_users 为空，无法注册验证码输入会话（请在该插件配置里填写接收登录消息的企业微信 userid）")
            return
        self._input_session_ids = []
        for u in users:
            try:
                _input_req = plugin_input_interaction_manager.create_or_replace(
                    user_id=u,
                    plugin_id=self.__class__.__name__,
                    channel=MessageChannel.Wechat,
                    source=None,
                    username=None,
                    timeout_seconds=timeout_seconds,
                )
                self._input_session_ids.append(_input_req.request_id)
                logger.info(f"已为用户 {u} 注册插件输入会话：{_input_req.request_id}（{timeout_seconds}s）")
            except Exception as e:
                logger.error(f"为用户 {u} 注册插件输入会话失败（将回退旧事件方式）：{e}")
        # 兼容单会话字段
        self._input_session_id = self._input_session_ids[0] if self._input_session_ids else None

    def _clear_code_input_session(self):
        """本地改造（2026-09-20）：清理验证码输入会话，避免登录结束后仍拦截用户消息。"""
        for sid in list(self._input_session_ids or []):
            try:
                plugin_input_interaction_manager.remove(sid)
                logger.info(f"已清理验证码输入会话：{sid}")
            except Exception as e:
                logger.error(f"清理验证码输入会话失败：{e}")
        self._input_session_ids = []
        self._input_session_id = None
    
    def send_cookie_status(self):
        if not self._cookie_valid:
            self.post_message(channel=MessageChannel.Wechat,mtype=NotificationType.Plugin,title = "企业微信Cookie失效",text = "回复下述指令唤起一次登录\n#登录企业微信",userid=self._qr_send_users)

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """
        定义远程控制命令
        :return: 命令关键字、事件、描述、附带数据
        """
        return [{
            "cmd": "/weworkippw",
            "event": EventType.PluginAction,
            "desc": "微信应用检测动态IP",
            "category": "",
            "data": {
                "action": "weworkippw"
            }
        }]

    def get_service(self) -> List[Dict[str, Any]]:
        """
        注册插件公共服务
        [{
            "id": "服务ID",
            "name": "服务名称",
            "trigger": "触发器：cron/interval/date/CronTrigger.from_crontab()",
            "func": self.xxx,
            "kwargs": {} # 定时器参数
        }]
        """
        if self._enabled and self._check_cron:
            return [{
                "id": "WeWorkIPPW",
                "name": "微信应用自动配置动态公网IP",
                "trigger": CronTrigger.from_crontab(self._check_cron),
                "func": self.check,
                "kwargs": {}
            }]
        return []
            
    def get_api(self) -> List[Dict[str, Any]]:
        pass

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "enabled",
                                            "label": "启用插件",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "onlyonce",
                                            "label": "立即检测一次IP",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "overwrite",
                                            "label": "覆盖模式",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "use_cookiecloud",
                                            "label": "使用CookieCloud获取cookie",
                                        },
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "schedule_login",
                                            "label": "自动登录",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "cron",
                                            "label": "检测IP周期",
                                            "placeholder": "*/11 * * * *",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VTextField",
                                        "props": {
                                            "model": "status_cron",
                                            "label": "Cookie失效通知周期 仅在关闭自动登录时生效",
                                            "placeholder": "0 * * * *",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "cookie_header",
                                            "label": "非必填项:COOKIE",
                                            "rows": 1,
                                            "placeholder": "非必须填写项。手动提取HeaderString格式的Cookie，仅在未使用CC和内置登录的情况下使用。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "wechatUrl",
                                            "label": "必填项:MP应用网址",
                                            "rows": 2,
                                            "placeholder": "企业微信应用的管理网址 多个地址用,分隔 地址类似于https://work.weixin.qq.com/wework_admin/frame#/apps/modApiApp/00000000000",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12},
                                "content": [
                                    {
                                        "component": "VTextarea",
                                        "props": {
                                            "model": "qr_send_users",
                                            "label": "非必填项:指定企业微信成员ID接收登录二维码,不填则发送给所有成员",
                                            "rows": 2,
                                            "placeholder": "ID查看路径: 企业微信-工作台-管理企业-成员与部门管理-单击成员-账号的值",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "默认关闭自动登录，发送 #登录企业微信 至MP应用则可以唤起一次登录操作。如果需要验证手机，把验证码按照格式 #123456 发送到MP应用。",
                                        },
                                    },
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "若开启自动登录，Cookie失效后会自动循环登录流程。若未及时登录会导致MP应用聊天框被塞满二维码。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "默认开启CookieCloud，会优先从CC同步cookie使用，建议开启。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "覆盖模式: 开启后新IP会直接覆写到已填写的IP列表，关闭则把新IP添加到已有列表里。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "检测IP周期：获取动态公网IP的间隔，推荐几分钟检测一次，有新IP才会请求企业微信管理更改。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "微信通知代理地址记得改回官方地址https://qyapi.weixin.qq.com/并重启MP。",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {
                                    "cols": 12,
                                },
                                "content": [
                                    {
                                        "component": "VAlert",
                                        "props": {
                                            "type": "info",
                                            "variant": "tonal",
                                            "text": "具体介绍和其他问题在项目主页，推荐先看一次：https://github.com/suraxiuxiu/MoviePilot-Plugins",
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ], {
            "enabled": False,
            "cron": "",
            "overwrite": False,
            "use_cookiecloud": True,
            "onlyonce": False,
            "cookie_header": "",
            "wechatUrl": "",
            "qr_send_users":"",
            "schedule_login": False,
            "status_cron" : "0 * * * *"
        }

    def get_page(self) -> List[dict]:
        if not self._enabled:
            vaild_text = "插件未启用"
            color =  "#F0E68C"
        elif self._cookie_valid:
            vaild_text = "缓存有效"
            color =  "#32CD32"
        else:
            vaild_text = "缓存失效"
            color =  "#ff0000"
            
        base_content = [
                            {
                                "component": "div",
                                "props": {
                                    "style": {
                                        "textAlign": "center" 
                                    }
                                },
                                "content": [
                                    {
                                        "component": "div",
                                        "text": vaild_text,
                                        "props": {
                                            "style": {
                                                "fontSize": "22px",
                                                "fontWeight": "bold",
                                                "color": "#ffffff",
                                                "backgroundColor": color,
                                                "padding": "8px",
                                                "borderRadius": "5px",
                                                "display": "inline-block", 
                                                "textAlign": "center",
                                                "marginBottom": "40px"
                                            }
                                        }
                                    }
                                ]
                            },
                            {
                                "component": "VRow",
                                "content": [
                                    {
                                        "component": "VCol",
                                        "props": {
                                            "cols": 12,
                                        },
                                        "content": [
                                            {
                                                "component": "VAlert",
                                                "props": {
                                                    "type": "info",
                                                    "variant": "tonal",
                                                    "text": "展示缓存状态。缓存失效后，在登录期间会展示登录二维码。",
                                                },
                                            }
                                        ],
                                    }
                                ],
                            },
                            {
                                "component": "VRow",
                                "content": [
                                    {
                                        "component": "VCol",
                                        "props": {
                                            "cols": 12,
                                        },
                                        "content": [
                                            {
                                                "component": "VAlert",
                                                "props": {
                                                    "type": "info",
                                                    "variant": "tonal",
                                                    "text": "登录二维码也会发送到企业微信MP应用上，点开图片后可长按识别登录，此处二维码做备用登录。",
                                                },
                                            }
                                        ],
                                    }
                                ],
                            },
                            {
                                "component": "VRow",
                                "content": [
                                    {
                                        "component": "VCol",
                                        "props": {
                                            "cols": 12,
                                        },
                                        "content": [
                                            {
                                                "component": "VAlert",
                                                "props": {
                                                    "type": "info",
                                                    "variant": "tonal",
                                                    "text": "二维码获取会有间隔，如果不显示二维码，关闭窗口等一会再进即可。",
                                                },
                                            }
                                        ],
                                    }
                                ],
                            }
                        ]
        img_src = "https://gitee.com/suraxiuxiu/image/raw/master/loading-M.gif"
        if self._cookie_valid or not self._enabled:
            qr_tip = ""
        elif os.path.exists(self.qr_path):
            qr_tip = "扫描二维码登录"
        else:
            qr_tip = "二维码被玛露希尔爆破了,等一会再来吧"
        
        if os.path.exists(self.qr_path) and self._enabled and not self._cookie_valid:
            with open(self.qr_path, 'rb') as image_file:
                image_data = image_file.read()
                base64_image = base64.b64encode(image_data).decode('utf-8')
                img_src = f"data:image/png;base64,{base64_image}"
        
        # 如果开启了内置登录，插入二维码的组件
        if not self._cookie_valid:
            base_content[1:1] = [ 
                                    {
                                        "component": "div",
                                        "text": qr_tip,
                                        "props": {
                                            "class": "text-center"
                                        }
                                    },
                                    {
                                        "component": "img",
                                        "props": {
                                            "src": img_src,
                                            "style": {
                                                "width": "auto",
                                                "height": "auto",
                                                "maxWidth": "100%",
                                                "maxHeight": "100%",
                                                "display": "block",
                                                "margin": "0 auto"
                                            }
                                        }
                                    }
                                ]
        return base_content

    def stop_service(self):
        """
        退出插件
        本地改造（2026-09-20）：
        - 不再在主线程直接 close Playwright 浏览器（跨线程 close 会抛
          "Cannot switch to a different thread"）。
        - 改为置 _stop_flag，让 login() 的等待循环提前退出；
          scheduler 用 shutdown(wait=False) 不阻塞，避免重载/停止被卡住。
        - 浏览器由 login() 内的 with sync_playwright() 块自行关闭。
        """
        try:
            # 本地改造（2026-10-07）：登录流程正在等待扫码时，
            # 文件监测线程会 reload_plugin -> init_plugin -> stop_service，
            # 直接把 _stop_flag 置位会中断登录（表现为"插件停止,终止登录"）。
            # 此时只记录请求，等登录流程结束后再真正停止。
            # 本地改造（2026-10-07）：检查类级别的登录状态
            # （reload 时新实例 init_plugin 会重置实例属性，但类属性 _login_running
            #  仍反映真实登录状态；用类属性判断才能跨实例生效）
            # 本地改造（2026-10-07）：登录进行/排队时，不立即置 _stop_flag，
            # 而是启动后台线程等登录结束后再置位。
            # 背景：PLUGIN_AUTO_RELOAD 会在每次插件文件变化时 reload_plugin，
            # 而 wwlogin 是 date job——一旦开始执行就从调度器移除，
            # 导致 get_job("wwlogin") 恒为 None，无法靠它判断"登录即将开始"。
            # 表现为：重载时 stop_service 置 _stop_flag=True，
            # 随后旧实例上的登录循环检查到 True 立即退出（"插件停止,终止登录"），
            # 用户永远等不到扫码。
            # 本地改造（2026-10-07）：先置 _pending_stop 再检查，
            # 消除与登录循环的竞态窗口（stop_service 检查 _awaiting_scan
            # 时，登录循环可能还没置 _awaiting_scan=True）
            self._pending_stop = True
            if self._login_running or getattr(self, "_awaiting_scan", False):
                logger.warning("登录进行中，延迟置 _stop_flag 到登录结束后")
                # 后台等待登录结束（最多等 200s，覆盖 180s 扫码超时）
                def _deferred_stop(inst=self):
                    _waited = 0
                    while (inst._login_running or getattr(inst, "_awaiting_scan", False)) and _waited < 200:
                        time.sleep(1)
                        _waited += 1
                    logger.warning("登录已结束，补置 _stop_flag")
                    inst._stop_flag = True
                    if getattr(inst, "_pending_stop", False):
                        inst._pending_stop = False
                threading.Thread(target=_deferred_stop, daemon=True, name="deferred-stop").start()
                # 仍然清理 scheduler（但不置 _stop_flag，让登录继续）
                if self._scheduler:
                    if self._scheduler.running:
                        try:
                            self._scheduler.shutdown(wait=False)
                        except TypeError:
                            self._scheduler.shutdown()
                    self._scheduler = None
                return
            self._stop_flag = True
            self._driver = None
            # 本地改造（2026-10-07）：正常停止（非登录中），清除 _pending_stop
            self._pending_stop = False
            if self._scheduler:
                if self._scheduler.running:
                    try:
                        self._scheduler.shutdown(wait=False)
                    except TypeError:
                        self._scheduler.shutdown()
                self._scheduler = None
            # 登录结束后有延迟停止请求，补执行
            if getattr(self, "_pending_stop", False):
                logger.warning(">>> 补执行延迟的 stop_service")
                self._pending_stop = False
        except Exception as e:
            logger.error("退出插件失败：%s" % str(e))