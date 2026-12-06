#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
南京大学电费充值页面剩余电量监控脚本（自动无头模式）
支持配置文件和自动验证码识别
"""

# 导入PIL兼容性补丁
try:
    from pil_compatibility_patch import *
except ImportError:
    pass

import warnings
warnings.filterwarnings("ignore")

import time
import re
import json
import os
import random
from datetime import datetime
from urllib.parse import urlparse
try:
    # Python 3.9+ 内置 zoneinfo
    from zoneinfo import ZoneInfo
    BEIJING_TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    # 如果 zoneinfo 不可用，回退到 UTC 并记录（最终仍会生成时间，但无时区偏移）
    BEIJING_TZ = None
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.common.exceptions import TimeoutException, NoSuchElementException
import logging
from PIL import Image
import io
import ddddocr
import getpass
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email.mime.image import MIMEImage
from email.header import Header
from email import encoders

import pandas as pd
# 在导入 pyplot 之前设置 Agg 后端，避免字体问题和 GUI 依赖
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.ticker import MaxNLocator
import matplotlib.font_manager as fm
import numpy as np
import plotly.graph_objs as go

# PIL兼容性补丁 - 解决ANTIALIAS被弃用的问题
try:
    from PIL import Image
    if not hasattr(Image, 'ANTIALIAS'):
        Image.ANTIALIAS = Image.Resampling.LANCZOS
except ImportError:
    pass

class NJUElectricMonitor:
    def __init__(self, config_file="config_workflow.json"):
        """初始化监控器"""
        self.url = "https://epay.nju.edu.cn/epay/h5/nju/electric/index"
        self.config_file = config_file
        self.config = self.load_config()
        # 优先从环境变量读取凭据（由 GitHub Actions 注入），若不存在则使用配置文件中的值
        self.username = os.environ.get('NJU_USERNAME', self.config.get("username", ""))
        self.password = os.environ.get('NJU_PASSWORD', self.config.get("password", ""))
        self.auto_login = self.config.get("auto_login", True)
        self.headless_mode = self.config.get("headless_mode", True)
        # 默认验证码重试次数从 5 次降为 3 次，可在配置文件中通过 captcha_retry_count 覆盖
        self.captcha_retry_count = self.config.get("captcha_retry_count", 3)
        self.save_captcha_images = self.config.get("save_captcha_images", True)
        # 是否启用电量邮件告警
        self.enable_email_alert = bool(self.config.get("enable_email_alert", True))
        # 电量告警三档阈值，可在配置中覆盖（单位：度）
        self.alert_threshold_warn = float(self.config.get("alert_threshold_warn", 200))
        self.alert_threshold_high = float(self.config.get("alert_threshold_high", 10))
        self.alert_threshold_critical = float(self.config.get("alert_threshold_critical", 5))
        # 测试模式：在关键步骤保存页面快照到 data/test_snapshots_workflow
        self.test_mode = bool(self.config.get("test_mode", False))
        self.driver = None
        self.wait = None
        self.ocr_reader = None
        self.slider_model = None
        # workflow 专用验证码图片目录（在 run() 中初始化与清空）
        self.qr_pics_dir = None
        # 测试模式下的快照目录与计数器
        self.test_snapshot_dir = None
        self.snapshot_index = 0
        
        # 设置日志级别
        log_level = getattr(logging, self.config.get("log_level", "INFO"))
        self.setup_logging(log_level)
        
        self.setup_driver()
        self.setup_ocr()
        self.setup_slider_model()

    def setup_slider_model(self):
        """设置滑块缺口识别模型（captcha-recognizer）"""
        try:
            from captcha_recognizer.slider import Slider
            self.slider_model = Slider()
            self.logger.info("captcha-recognizer 滑块识别模型初始化成功")
        except Exception as e:
            self.logger.warning(f"captcha-recognizer 滑块识别模型初始化失败（滑块验证不可用）: {e}")
            self.slider_model = None

    def init_test_snapshot_dir(self):
        """在测试模式下初始化本次运行的页面快照目录 data/test_snapshots_workflow/YYYYmmdd_HHMMSS"""
        if not self.test_mode:
            return
        try:
            base_dir = os.path.join(os.path.dirname(__file__), "..", "data")
            root_dir = os.path.join(base_dir, "test_snapshots_workflow")
            os.makedirs(root_dir, exist_ok=True)

            now = datetime.now(BEIJING_TZ) if BEIJING_TZ else datetime.now()
            run_dir = os.path.join(root_dir, now.strftime("%Y%m%d_%H%M%S"))
            os.makedirs(run_dir, exist_ok=True)

            self.test_snapshot_dir = run_dir
            self.logger.info(f"测试模式已开启，本次页面快照目录: {run_dir}")
        except Exception as e:
            # 快照目录初始化失败不应阻塞主流程
            try:
                self.logger.warning(f"初始化测试快照目录失败: {e}")
            except Exception:
                pass

    def save_page_snapshot(self, label: str):
        """在测试模式下保存当前页面截图到快照目录，文件名带步骤标签。"""
        if not self.test_mode:
            return
        if not self.driver:
            return
        try:
            if not self.test_snapshot_dir:
                self.init_test_snapshot_dir()
                if not self.test_snapshot_dir:
                    return

            safe_label = re.sub(r"[^0-9A-Za-z_-]", "_", str(label))[:50]
            self.snapshot_index += 1
            filename = f"{self.snapshot_index:02d}_{safe_label}.png"
            path = os.path.join(self.test_snapshot_dir, filename)
            self.driver.save_screenshot(path)
            self.logger.info(f"[测试模式] 已保存页面快照: {path}")
        except Exception as e:
            try:
                self.logger.warning(f"保存页面快照失败: {e}")
            except Exception:
                pass

    def init_qr_pics_dir(self):
        """初始化并清空 workflow 运行使用的验证码图片目录 data/captcha_workflow"""
        try:
            base_dir = os.path.join(os.path.dirname(__file__), "..", "data")
            qr_dir = os.path.join(base_dir, "captcha_workflow")
            os.makedirs(qr_dir, exist_ok=True)

            # 清空目录下旧图片
            for name in os.listdir(qr_dir):
                path = os.path.join(qr_dir, name)
                try:
                    if os.path.isfile(path):
                        os.remove(path)
                except Exception:
                    # 清理失败不影响主流程
                    continue

            self.qr_pics_dir = qr_dir
            self.logger.info(f"已初始化并清空验证码图片目录: {qr_dir}")
        except Exception as e:
            # 目录初始化失败不应阻塞主流程，仅记录告警
            if hasattr(self, "logger"):
                self.logger.warning(f"初始化验证码图片目录失败: {e}")
        
    def setup_logging(self, log_level):
        """设置日志（按 年-月-日-时 生成文件名）"""
        log_dir = os.path.join(os.path.dirname(__file__), '..', 'logs')
        os.makedirs(log_dir, exist_ok=True)
        # 使用北京时间（Asia/Shanghai）作为日志文件名时间来源
        now = datetime.now(BEIJING_TZ) if BEIJING_TZ else datetime.now()
        log_filename = f"nju_electric_monitor-{now.strftime('%Y-%m-%d-%H')}.log"
        log_path = os.path.join(log_dir, log_filename)
        logging.basicConfig(
            level=log_level,
            format='%(asctime)s - %(levelname)s - %(message)s',
            handlers=[
                logging.FileHandler(log_path, encoding='utf-8'),
                logging.StreamHandler()
            ]
        )
        self.logger = logging.getLogger(__name__)
        # 尝试设置 matplotlib 字体回退（确保日志可见时记录）
        try:
            self.setup_fonts()
        except Exception:
            # 字体设置不应阻塞主流程
            self.logger.debug("字体初始化时出现异常，继续运行")
        
    def load_config(self):
        """加载配置文件：先从仓库根目录的指定文件读取，不覆盖 username/password"""
        try:
            # 支持相对路径，以 src 目录为基准回退到仓库根目录
            config_path = os.path.join(os.path.dirname(__file__), '..', self.config_file)
            config_path = os.path.abspath(config_path)
            if os.path.exists(config_path):
                with open(config_path, 'r', encoding='utf-8') as f:
                    cfg = json.load(f)
                    return cfg if isinstance(cfg, dict) else {}
            else:
                # 创建默认配置文件
                default_config = {
                    "username": "",
                    "password": "",
                    "auto_login": True,
                    "headless_mode": True,
                    "captcha_retry_count": 10,
                    "save_captcha_images": True,
                    "log_level": "INFO",
                    "test_mode": False,
                    "enable_email_alert": True,
                    "alert_threshold_warn": 200,
                    "alert_threshold_high": 10,
                    "alert_threshold_critical": 5
                }
                with open(config_path, 'w', encoding='utf-8') as f:
                    json.dump(default_config, f, indent=4, ensure_ascii=False)
                return default_config
        except Exception as e:
            print(f"加载配置文件失败: {e}")
            return {}
        
    def save_config(self):
        """保存配置文件（注意不要提交 username/password 到仓库）"""
        try:
            self.config["username"] = ""
            self.config["password"] = ""
            config_path = os.path.join(os.path.dirname(__file__), '..', self.config_file)
            config_path = os.path.abspath(config_path)
            with open(config_path, 'w', encoding='utf-8') as f:
                json.dump(self.config, f, indent=4, ensure_ascii=False)
        except Exception as e:
            self.logger and self.logger.warning(f"保存配置文件失败: {e}")
        
    def setup_driver(self):
        """设置Chrome浏览器驱动"""
        import platform, shutil
        chrome_options = Options()
        if self.headless_mode:
            # 在新版本 Chrome 中使用 --headless=new 更稳定
            try:
                chrome_options.add_argument("--headless=new")
            except Exception:
                chrome_options.add_argument("--headless")
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--disable-gpu")
        chrome_options.add_argument("--window-size=1920,1080")
        chrome_options.add_argument("--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36")
        chrome_options.add_argument("--disable-extensions")
        chrome_options.add_argument("--disable-plugins")
        try:
            # 根据平台选择 driver：Windows 优先使用仓库内的 chromedriver；Linux/macOS 优先使用系统 PATH 中的 chromedriver
            driver_path = None
            system = platform.system().lower()
            if system.startswith('win'):
                chromedriver_path = os.path.join(os.path.dirname(__file__), '..', 'chromedriver-win64', 'chromedriver.exe')
                if os.path.exists(chromedriver_path):
                    driver_path = chromedriver_path
            else:
                # 尝试系统 chromedriver
                possible = shutil.which('chromedriver') or shutil.which('chromedriver.exe')
                if possible:
                    driver_path = possible
                else:
                    # 尝试仓库内的可执行（如果存在并可执行）
                    repo_driver = os.path.join(os.path.dirname(__file__), '..', 'chromedriver-win64', 'chromedriver.exe')
                    if os.path.exists(repo_driver):
                        driver_path = repo_driver

            if driver_path:
                try:
                    # 在非 Windows 平台上确保可执行权限
                    if not system.startswith('win'):
                        try:
                            os.chmod(driver_path, 0o755)
                        except Exception:
                            pass
                    service = Service(driver_path)
                    self.driver = webdriver.Chrome(service=service, options=chrome_options)
                    self.logger.info(f"使用指定 ChromeDriver: {driver_path}")
                except Exception as e:
                    # 如果指定路径的 chromedriver 无法启动（例如 GitHub Actions 上的 /usr/bin/chromedriver
                    # 与浏览器版本不匹配），回退到 Selenium Manager 自动管理的驱动
                    self.logger.warning(f"使用指定 ChromeDriver 失败 ({driver_path}): {e}，尝试使用 Selenium Manager 自动管理驱动")
                    self.driver = webdriver.Chrome(options=chrome_options)
                    self.logger.info("已切换为 Selenium Manager 自动管理的 ChromeDriver")
            else:
                # 未发现可用的本地 chromedriver，直接交给 Selenium Manager 自动下载/管理
                self.driver = webdriver.Chrome(options=chrome_options)
                self.logger.info("未找到本地 ChromeDriver，使用 Selenium Manager 自动管理驱动")

            # 限制页面加载时间，避免网络异常时长时间挂起
            try:
                self.driver.set_page_load_timeout(60)
            except Exception as e:
                self.logger.warning(f"设置页面加载超时失败: {e}")

            self.wait = WebDriverWait(self.driver, 20)
        except Exception as e:
            self.logger.error(f"浏览器驱动初始化失败: {e}")
            raise
        
    def setup_ocr(self):
        """设置OCR识别器（使用 ddddocr，免模型文件管理）"""
        try:
            # 使用验证码专用的 ddddocr 引擎，无需单独下载/管理模型文件
            self.ocr_reader = ddddocr.DdddOcr(show_ad=False)
            self.logger.info("ddddocr 识别器初始化成功")
        except Exception as e:
            self.logger.error(f"ddddocr 识别器初始化失败: {e}")
            raise
    
    def setup_fonts(self):
        """为 matplotlib 配置可用的中英文字体回退列表，并记录选中的字体供调试。

        优先尝试常见 Windows 字体，然后尝试在 Linux runner 常见的 Noto/WenQuanYi/DejaVu 系列。
        """
        try:
            # 设置 matplotlib 使用非交互式后端，避免字体问题
            import matplotlib
            matplotlib.use('Agg', force=True)
            
            # 优先级列表（按首选到次选）
            preferred_fonts = [
                'Noto Sans CJK SC',
                'WenQuanYi Micro Hei',
                'WenQuanYi Zen Hei',
                'DejaVu Sans',
                'Microsoft YaHei',
                'Segoe UI',
                'Arial Unicode MS',
                'Noto Sans CJK JP',
                'Noto Sans',
                'Arial'
            ]

            # 使用已导入的 plt 设置 rcParams
            try:
                plt.rcParams['font.family'] = 'sans-serif'
                plt.rcParams['font.sans-serif'] = preferred_fonts
                # 禁用字体权重警告
                plt.rcParams['font.weight'] = 'normal'
            except Exception:
                # 如果 plt 不可用，跳过字体设置
                self.logger.debug('plt 或 matplotlib 不可用，跳过字体设置')

            # 记录第一个可用字体（用于调试日志）
            available = None
            for fname in preferred_fonts:
                try:
                    fpath = fm.findfont(fname, fallback_to_default=True)
                    if fpath and os.path.exists(fpath):
                        available = fname
                        break
                except Exception:
                    continue

            if available:
                self.logger.info(f"Matplotlib 字体设置：使用回退字体列表，首选可用字体: {available}")
            else:
                self.logger.warning("Matplotlib 未找到首选中英文字体，已设置回退列表，但渲染可能仍使用默认字体")
        except Exception as e:
            try:
                self.logger.warning(f"设置 matplotlib 字体回退时出错: {e}")
            except Exception:
                pass
    
    def get_user_credentials(self):
        """获取用户登录凭据（在非交互环境下不提示保存）"""
        import sys
        # 如果已从环境变量或配置中得到凭据，则不会提示输入
        if not self.username:
            # 仅在交互式终端才请求输入
            if sys.stdin.isatty():
                self.username = input("请输入用户名: ").strip()
            else:
                self.logger.warning("非交互环境且未提供用户名，无法继续")
                return
        if not self.password:
            if sys.stdin.isatty():
                self.password = getpass.getpass("请输入密码: ")
            else:
                self.logger.warning("非交互环境且未提供密码，无法继续")
                return
    
    def wait_for_login_form(self):
        """等待登录表单加载"""
        try:
            self.logger.info("等待登录表单加载...")

            # 新版统一认证页面会把登录表单模板复制到 #loginViewDiv 中渲染，
            # 页面源码里还保留着若干隐藏的同名 ID 模板；这里优先等待可见副本出现
            def _form_ready(driver):
                if driver.find_elements(By.CSS_SELECTOR, "#loginViewDiv #username"):
                    return True
                try:
                    return any(el.is_displayed() for el in driver.find_elements(By.ID, "username"))
                except Exception:
                    return False

            self.wait.until(_form_ready)
            self.logger.info("登录表单已加载")
            return True
        except TimeoutException:
            self.logger.warning("登录表单加载超时")
            return False

    @staticmethod
    def _is_electric_page(url):
        """判断 URL 是否真的在 epay 电费页（只看 host 和 path，避免被 service 参数误判）"""
        try:
            parsed = urlparse(url or "")
        except Exception:
            return False
        return (parsed.netloc.lower().endswith("epay.nju.edu.cn")
                and "electric" in parsed.path.lower())

    @staticmethod
    def _is_auth_login_page(url):
        """判断 URL 是否停留在统一认证登录页"""
        try:
            parsed = urlparse(url or "")
        except Exception:
            return False
        return ("authserver.nju.edu.cn" in parsed.netloc.lower()
                and "/login" in parsed.path.lower())

    def _get_login_error_texts(self):
        """读取登录页可见的错误提示（兼容新版 #showErrorTip 与旧版提示元素）"""
        selectors = [
            "#showErrorTip", "#pwdErrorTip", "#nameErrorTip", "#captchaErrorTip",
            "#msg1", ".form-errorTip", ".toast-message", ".toast",
        ]
        texts = []
        for selector in selectors:
            try:
                for element in self.driver.find_elements(By.CSS_SELECTOR, selector):
                    try:
                        if element.is_displayed():
                            text = (element.text or "").strip()
                            if text and text not in texts:
                                texts.append(text)
                    except Exception:
                        continue
            except Exception:
                continue
        return texts

    def _wait_slider_result(self, timeout=10):
        """滑块拖拽后等待页面给出明确结果。

        返回 True：已跳转到电费页（或出现成功标记）；
        返回 False：超时仍无明确结果（滑块还在 / 回到登录页等）。
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                current_url = self.driver.current_url or ""
            except Exception:
                current_url = ""

            if self._is_electric_page(current_url):
                self.logger.info(f"滑块验证通过：已跳转到电费页 {current_url}")
                return True

            for selector in ["[class*='success']", ".verify-success", ".sliderContainer.success"]:
                try:
                    elem = self.driver.find_element(By.CSS_SELECTOR, selector)
                    if elem.is_displayed():
                        self.logger.info("滑块验证通过（检测到成功标记）")
                        return True
                except NoSuchElementException:
                    pass

            # 回到登录页且出现错误提示，说明本次验证/登录失败
            if self._is_auth_login_page(current_url):
                error_texts = self._get_login_error_texts()
                if error_texts:
                    self.logger.warning(f"滑块后回到登录页，错误提示: {error_texts}")
                    return False

            time.sleep(0.5)
        return False

    def _check_page_accessible(self):
        """检查当前页面是否为 Chrome 网络错误页，返回 (是否可访问, 原因)"""
        try:
            current_url = (self.driver.current_url or '').strip()
        except Exception:
            current_url = ''

        if current_url.lower().startswith('chrome-error://'):
            return False, '浏览器停留在网络错误页（chrome-error://）'

        try:
            title = (self.driver.title or '').strip()
        except Exception:
            title = ''
        lowered_title = title.lower()
        if ('无法访问' in title or "can't be reached" in lowered_title
                or 'can’t be reached' in lowered_title):
            return False, f'页面标题: {title}'

        try:
            body_text = self.driver.find_element(By.TAG_NAME, 'body').text or ''
        except Exception:
            body_text = ''

        keywords = [
            '无法访问', '关闭了连接', '检查代理和防火墙',
            "this site can't be reached", 'this site can’t be reached',
            'err_connection', 'err_name_not_resolved', 'err_timed_out',
            'err_internet_disconnected', 'err_proxy_connection_failed',
        ]
        lowered = body_text.lower()
        for keyword in keywords:
            if keyword in lowered:
                return False, f'页面提示网络错误（{keyword.upper()}）'

        return True, ''

    def _find_visible_element(self, by, value):
        """查找第一个可见且可用的元素（页面中存在多个同 ID 的隐藏模板，不能直接用 find_element）"""
        try:
            for element in self.driver.find_elements(by, value):
                try:
                    if element.is_displayed() and element.is_enabled():
                        return element
                except Exception:
                    continue
        except Exception as e:
            self.logger.warning(f"查找元素失败 ({by}={value}): {e}")
        return None

    def _fill_input(self, element, value):
        """填写输入框；send_keys 失败（如 readonly/不可交互）时退化为 JS 赋值并触发事件"""
        try:
            element.clear()
            element.send_keys(value)
            return True
        except Exception as e:
            self.logger.warning(f"send_keys 填写失败，改用 JS 赋值: {e}")
            try:
                self.driver.execute_script(
                    "const el = arguments[0], v = arguments[1];"
                    "el.removeAttribute('readonly');"
                    "el.removeAttribute('disabled');"
                    "el.focus();"
                    "const setter = Object.getOwnPropertyDescriptor("
                    "window.HTMLInputElement.prototype, 'value').set;"
                    "setter.call(el, v);"
                    "el.dispatchEvent(new Event('input', {bubbles: true}));"
                    "el.dispatchEvent(new Event('change', {bubbles: true}));",
                    element,
                    value,
                )
                return True
            except Exception as e2:
                self.logger.error(f"JS 填写输入框失败: {e2}")
                return False

    def fill_login_form(self):
        """填写登录表单（账号密码登录）"""
        try:
            self.logger.info("开始填写登录表单...")

            # 新版统一认证页面默认可能停留在“验证码登录”页签：该页签只有 #username，
            # 没有可见的 #password，直接按 ID 查找会命中隐藏模板并报
            # “element not interactable”。因此先确保切换到“账号登录”页签。
            password_input = self._find_visible_element(
                By.CSS_SELECTOR, ".login-main .m-account #password"
            )
            if password_input is None:
                is_user_login = self.driver.execute_script(
                    "return String(window.is_userNameLogin)"
                )
                self.logger.info(
                    f"账号密码表单不可见（页面 is_userNameLogin={is_user_login}），"
                    "尝试切换到“账号登录”..."
                )

                tab = self._find_visible_element(By.ID, "userNameLogin_a")
                if tab is not None:
                    try:
                        tab.click()
                        self.logger.info("已点击“账号登录”页签")
                    except Exception as e:
                        self.logger.warning(f"点击“账号登录”页签失败: {e}")

                password_input = self._find_visible_element(
                    By.CSS_SELECTOR, ".login-main .m-account #password"
                )

                if password_input is None:
                    # 校外/CI 网络下服务端会设置 is_userNameLogin=false 并移除“账号登录”页签，
                    # 但页面源码中仍保留隐藏的账号密码表单模板，这里手动渲染出来继续登录
                    try:
                        injected = self.driver.execute_script(
                            "const tpl = document.getElementById('pwdLoginDiv');"
                            "const view = document.getElementById('loginViewDiv');"
                            "if (!tpl || !view) return false;"
                            "view.innerHTML = tpl.innerHTML;"
                            "view.querySelectorAll('.no-auto-input').forEach("
                            "  el => el.removeAttribute('readonly'));"
                            "return true;"
                        )
                    except Exception as e:
                        injected = False
                        self.logger.warning(f"渲染账号密码表单模板失败: {e}")

                    if injected:
                        self.logger.info("已渲染隐藏的账号密码登录表单")
                        password_input = self._find_visible_element(
                            By.CSS_SELECTOR, ".login-main .m-account #password"
                        )

            if password_input is None:
                self.logger.error(
                    "未找到可用的密码输入框（当前网络环境可能被限制使用账号密码登录）"
                )
                return False

            # 页面加载或切换页签后，reloadInput() 会临时给密码框加 readonly，等待其移除
            try:
                WebDriverWait(self.driver, 5).until(
                    lambda d: d.execute_script(
                        "const el = arguments[0];"
                        "return !el.hasAttribute('readonly') && !el.disabled"
                        " && el.getBoundingClientRect().height > 0;",
                        password_input,
                    )
                )
            except Exception as e:
                self.logger.warning(f"等待密码输入框可交互超时: {e}")

            username_input = self._find_visible_element(
                By.CSS_SELECTOR, ".login-main .m-account #username"
            )
            if username_input is None:
                self.logger.error("未找到用户名输入框")
                return False

            if not self._fill_input(username_input, self.username):
                self.logger.error("用户名填写失败")
                return False
            self.logger.info("用户名填写完成")

            if not self._fill_input(password_input, self.password):
                self.logger.error("密码填写失败")
                return False
            self.logger.info("密码填写完成")

            return True

        except Exception as e:
            self.logger.error(f"填写登录表单时出错: {e}")
            return False
    
    def capture_captcha_image(self):
        """捕获验证码图片（直接截取页面元素）"""
        try:
            self.logger.info("查找验证码图片...")
            try:
                captcha_elem = self.driver.find_element(By.ID, "captchaImg")
                if captcha_elem.is_displayed():
                    self.logger.info("找到验证码图片，开始截图...")
                    img_bytes = captcha_elem.screenshot_as_png
                    img = Image.open(io.BytesIO(img_bytes))
                    self.logger.info("验证码图片截取成功")
                    return captcha_elem, img
                else:
                    self.logger.warning("验证码图片不可见")
                    return None, None
            except NoSuchElementException:
                self.logger.warning("未找到验证码图片")
                return None, None
        except Exception as e:
            self.logger.error(f"捕获验证码图片时出错: {e}")
            return None, None

    def recognize_captcha(self, captcha_img):
        """识别验证码（使用 ddddocr，简化为直接整图分类）。"""
        try:
            if not captcha_img:
                return None

            if not self.ocr_reader:
                self.logger.error("ddddocr 未初始化")
                return None

            self.logger.info("开始使用 ddddocr 识别验证码...")

            # 将 PIL 图像编码为 PNG 字节流供 ddddocr 识别
            buf = io.BytesIO()
            try:
                img_rgb = captcha_img.convert('RGB')
            except Exception:
                img_rgb = captcha_img
            img_rgb.save(buf, format="PNG")
            img_bytes = buf.getvalue()

            try:
                raw_text = self.ocr_reader.classification(img_bytes)
            except Exception as e:
                self.logger.error(f"ddddocr 识别出错: {e}")
                return None

            if not raw_text:
                self.logger.warning("ddddocr 未返回任何结果")
                return None

            # 清洗并规范化结果：仅保留字母数字，统一为大写
            text_clean = re.sub(r"[^A-Za-z0-9]", "", str(raw_text).strip())
            text_clean = text_clean.upper()

            if not text_clean:
                self.logger.warning(f"ddddocr 结果无有效字符: raw={raw_text!r}")
                return None

            if len(text_clean) != 4:
                self.logger.info(f"ddddocr 返回长度为 {len(text_clean)} 的结果: {text_clean!r}，尝试截取前4位")
                if len(text_clean) >= 4:
                    text_clean = text_clean[:4]
                else:
                    # 长度不足4，交由外层重试逻辑
                    return None

            self.logger.info(f"ddddocr 最终验证码识别结果: {text_clean}")
            return text_clean

        except Exception as e:
            self.logger.error(f"识别验证码时出错: {e}")
            return None
    
    def preprocess_captcha_image(self, img):
        """预处理验证码图像 - 采用轻预处理策略避免过度处理导致字符失真"""
        try:
            # 策略：先轻度增强，避免过度二值化导致字符丢失
            # 1. 转为 RGB 确保格式一致
            if img.mode != 'RGB':
                img = img.convert('RGB')
            
            # 2. 调整大小以提升 OCR 精度（使用高质量重采样）
            try:
                img = img.resize((img.width * 2, img.height * 2), Image.Resampling.LANCZOS)
            except AttributeError:
                img = img.resize((img.width * 2, img.height * 2), Image.ANTIALIAS)
            
            # 3. 对比度增强（轻度）
            try:
                from PIL import ImageEnhance
                enhancer = ImageEnhance.Contrast(img)
                img = enhancer.enhance(1.3)  # 轻度增强
            except Exception:
                pass
            
            # 4. 尝试 OpenCV 轻量级处理（如果可用）
            try:
                import cv2
                import numpy as _np
                img_cv = _np.array(img)
                # 轻度高斯模糊去噪
                img_cv = cv2.GaussianBlur(img_cv, (3, 3), 0.5)
                return Image.fromarray(img_cv)
            except Exception:
                # OpenCV 不可用或处理失败，直接返回增强后的图像
                return img
            
        except Exception as e:
            self.logger.warning(f"图像预处理失败: {e}")
            return img
    
    def generate_alternative_images(self, img):
        """生成多种处理后的图像用于识别"""
        alternative_images = []
        
        try:
            # 原始图像
            alternative_images.append(img)
            
            # 灰度图像
            if img.mode != 'L':
                alternative_images.append(img.convert('L'))
            
            # 放大图像 - 使用兼容的重采样方法
            try:
                enlarged = img.resize((img.width * 3, img.height * 3), Image.Resampling.LANCZOS)
            except AttributeError:
                # 如果Resampling不可用，使用ANTIALIAS
                enlarged = img.resize((img.width * 3, img.height * 3), Image.ANTIALIAS)
            alternative_images.append(enlarged)
            
            # 高对比度图像
            from PIL import ImageEnhance
            enhancer = ImageEnhance.Contrast(img)
            high_contrast = enhancer.enhance(2.0)
            alternative_images.append(high_contrast)
            
            # 锐化图像
            from PIL import ImageFilter
            sharpened = img.filter(ImageFilter.SHARPEN)
            alternative_images.append(sharpened)

            # 尝试基于 OpenCV 的自适应预处理变体（若可用）
            try:
                pre_cv = self.preprocess_captcha_image(img)
                if pre_cv is not None:
                    alternative_images.append(pre_cv)
            except Exception:
                pass
            
        except Exception as e:
            self.logger.warning(f"生成替代图像失败: {e}")
        
        return alternative_images

    def get_captcha_element(self):
        """返回验证码的 WebElement（如果存在），否则返回 None"""
        try:
            return self.driver.find_element(By.ID, "captchaImg")
        except Exception:
            return None

    def wait_for_captcha_refresh(self, prev_elem, timeout=8):
        """等待验证码元素刷新：优先等待 prev_elem 变为 stale，否则等待 src 属性变化。"""
        try:
            if prev_elem is None:
                return self.get_captcha_element()
            try:
                # 等待旧元素变为 stale（被替换）
                WebDriverWait(self.driver, timeout).until(EC.staleness_of(prev_elem))
                return self.get_captcha_element()
            except Exception:
                # fallback: 等待 src 改变
                try:
                    prev_src = prev_elem.get_attribute('src')
                    def src_changed(driver):
                        el = self.get_captcha_element()
                        if not el:
                            return False
                        new_src = el.get_attribute('src')
                        return new_src and new_src != prev_src
                    WebDriverWait(self.driver, timeout).until(src_changed)
                    return self.get_captcha_element()
                except Exception:
                    return self.get_captcha_element()
        except Exception:
            return None

    def char_level_vote(self, candidates, target_len=4):
        """简单的字符级加权投票，用于在没有明确长度为 target_len 的候选时合成结果

        candidates: [{'text': str, 'prob': float, ...}, ...]
        """
        try:
            from collections import Counter
            # 过滤掉空文本
            cand_texts = [(c['text'], float(c.get('prob', 0.0))) for c in candidates if c.get('text')]
            if not cand_texts:
                return None

            # 使用出现频率最高的长度作为目标长度（优先 target_len）
            lengths = [len(t) for t, _ in cand_texts]
            if target_len not in lengths:
                # 允许偏差：选择最常见长度，或使用目标长度
                from statistics import mode
                try:
                    most_common_len = mode(lengths)
                except Exception:
                    most_common_len = max(set(lengths), key=lengths.count)
                target = target_len if target_len in lengths else most_common_len
            else:
                target = target_len

            # 对每个字符位置做加权投票
            result_chars = []
            for i in range(target):
                votes = Counter()
                for txt, prob in cand_texts:
                    if i < len(txt):
                        votes[txt[i]] += prob
                if votes:
                    result_chars.append(votes.most_common(1)[0][0])
                else:
                    # 没有投票，填空
                    result_chars.append('')

            res = ''.join(result_chars).strip()
            # 清理非字母数字
            res = re.sub(r'[^A-Za-z0-9]', '', res)
            return res if res else None
        except Exception:
            return None
    
    def fill_captcha(self, captcha_text):
        """填写验证码"""
        try:
            if not captcha_text:
                self.logger.warning("没有验证码文本可填写")
                return False
            
            self.logger.info("查找验证码输入框...")
            captcha_input = None

            # 1) 首选旧版精确 ID（向后兼容）
            try:
                captcha_input = self.driver.find_element(By.ID, "captchaResponse")
            except NoSuchElementException:
                captcha_input = None

            # 2) 若找不到，使用更宽松的 XPath 规则：id/name/placeholder 中包含 "captcha" 或 "验证码"
            if captcha_input is None:
                try:
                    xpath = "//input[" \
                            "contains(translate(@id,'CAPTCHA','captcha'),'captcha') or " \
                            "contains(translate(@name,'CAPTCHA','captcha'),'captcha') or " \
                            "contains(@placeholder,'验证码')" \
                            "]"
                    candidates = self.driver.find_elements(By.XPATH, xpath)
                    visible = [el for el in candidates if el.is_displayed() and el.is_enabled()]
                    if visible:
                        captcha_input = visible[0]
                        self.logger.info(f"通过 XPath 找到 {len(visible)} 个验证码候选输入框，使用第一个。")
                    else:
                        if candidates:
                            self.logger.warning(f"找到 {len(candidates)} 个疑似验证码输入框，但均不可见或不可用。")
                except Exception as e:
                    self.logger.warning(f"通过 XPath 查找验证码输入框时出错: {e}")

            if captcha_input is None:
                self.logger.error("未找到验证码输入框（ID 和 XPath 都未命中）")
                return False

            try:
                captcha_input.clear()
            except Exception:
                pass
            captcha_input.send_keys(captcha_text)
            self.logger.info("验证码填写完成")
            return True
                
        except Exception as e:
            self.logger.error(f"填写验证码时出错: {e}")
            return False
    
    def detect_verification_type(self):
        """
        检测当前页面的验证方式类型。
        返回: 'captcha' (传统验证码), 'slider' (滑块验证), 'none' (无需验证)
        """
        # 1. 检查是否有传统验证码图片
        try:
            captcha_elem = self.driver.find_element(By.ID, "captchaImg")
            if captcha_elem.is_displayed():
                self.logger.info("检测到传统验证码（captchaImg）")
                return 'captcha'
        except NoSuchElementException:
            pass

        # 2. 检查是否有滑块验证
        try:
            slider_div = self.driver.find_element(By.ID, "sliderDiv")
            if slider_div.is_displayed():
                self.logger.info("检测到滑块验证（sliderDiv）")
                return 'slider'
        except NoSuchElementException:
            pass

        # 3. 检查是否有滑块容器（点击登录后才出现的滑块）
        try:
            slider_container = self.driver.find_element(By.CSS_SELECTOR, ".sliderContainer")
            if slider_container.is_displayed():
                self.logger.info("检测到滑块验证容器（sliderContainer）")
                return 'slider'
        except NoSuchElementException:
            pass

        self.logger.info("未检测到任何验证方式")
        return 'none'

    def capture_slider_canvas(self):
        """截取滑块验证的 canvas 图片，返回 (img, dom_width, dom_height)"""
        try:
            canvas = self.driver.find_element(By.CSS_SELECTOR, "canvas.block")
            if canvas.is_displayed():
                img_bytes = canvas.screenshot_as_png
                img = Image.open(io.BytesIO(img_bytes))
                dom_width = int(canvas.get_attribute("width") or 0)
                dom_height = int(canvas.get_attribute("height") or 0)
                return img, dom_width, dom_height
        except Exception as e:
            self.logger.error(f"截取滑块 canvas 失败: {e}")
        return None, 0, 0

    def detect_slider_gap(self, img, dom_width):
        """
        用 captcha-recognizer 检测滑块缺口位置。
        关键：将截图坐标换算为 DOM 坐标（screenshot_as_png 可能放大 1.5 倍）。
        返回缺口左边缘的 DOM 坐标（拖拽偏移量），失败返回 None。
        """
        if not self.slider_model:
            self.logger.error("滑块识别模型未初始化")
            return None

        try:
            # 保存临时文件供模型识别
            tmp_dir = os.path.join(os.path.dirname(__file__), '..', 'data')
            os.makedirs(tmp_dir, exist_ok=True)
            tmp_path = os.path.join(tmp_dir, 'slider_temp_canvas.png')
            img.save(tmp_path)

            box, confidence = self.slider_model.identify(tmp_path)

            screenshot_w = img.size[0]

            # 计算缩放比例并换算为 DOM 坐标
            if dom_width > 0:
                scale_x = screenshot_w / dom_width
            else:
                scale_x = 1.0

            gap_x = box[0] / scale_x

            self.logger.info(
                f"滑块缺口 box=[{box[0]:.0f},{box[1]:.0f},{box[2]:.0f},{box[3]:.0f}], "
                f"confidence={confidence:.3f}, 截图={screenshot_w}px, DOM={dom_width}px, "
                f"缩放={scale_x:.2f}x, 拖拽偏移={gap_x:.0f}px"
            )
            return gap_x
        except Exception as e:
            self.logger.error(f"滑块缺口检测失败: {e}")
            return None

    def generate_slider_track(self, distance):
        """
        生成人类拖拽轨迹：加速-减速两段式物理模型。
        返回步长列表（整数），总距离精确等于 distance。
        """
        import random
        distance = int(round(distance))
        if distance <= 0:
            return []

        track = []
        current = 0
        mid = distance * 4 / 5
        t = 0.2
        v = 0

        while current < distance:
            if current < mid:
                a = 2 + random.uniform(0.5, 1.5)
            else:
                a = -1.5 - random.uniform(0, 0.5)
            v0 = v
            v = v0 + a * t
            if current > distance * 0.8:
                v = max(v, 0.5)
            move = v0 * t + 0.5 * a * t * t
            move = max(move, 1)
            current += move
            track.append(round(move))

        # 确保总距离精确
        total = sum(track)
        if total != distance:
            track[-1] += (distance - total)

        return track

    def perform_slider_drag(self, offset_x, max_retries=2):
        """
        执行滑块拖拽，支持失败自动重试。
        返回 True 表示验证通过，False 表示验证失败。
        """
        import random
        from selenium.webdriver.common.action_chains import ActionChains
        
        for attempt in range(1, max_retries + 1):
            try:
                self.logger.info(f"滑块拖拽尝试 {attempt}/{max_retries} (偏移={offset_x:.0f}px)")

                # 定位滑块按钮
                slider_btn = None
                for selector in [".sliderContainer .slider", ".verify-move-block", ".slide-btn"]:
                    try:
                        btn = self.driver.find_element(By.CSS_SELECTOR, selector)
                        if btn.is_displayed():
                            slider_btn = btn
                            break
                    except NoSuchElementException:
                        continue

                if not slider_btn:
                    self.logger.error("未找到滑块按钮")
                    return False

                # 生成轨迹并执行拖拽
                track = self.generate_slider_track(offset_x)

                actions = ActionChains(self.driver)
                actions.click_and_hold(slider_btn).perform()
                time.sleep(random.uniform(0.1, 0.2))

                for step in track:
                    actions.move_by_offset(step, 0).perform()
                    time.sleep(random.uniform(0.01, 0.03))

                time.sleep(0.1)
                actions.release().perform()
                time.sleep(2)

                # 检查验证结果：以是否真正跳转到电费页为准，
                # 不能只看 sliderDiv 消失（页面刷新回登录页时它也会消失）
                if self._wait_slider_result(timeout=10):
                    return True

                try:
                    current_url = self.driver.current_url or ""
                except Exception:
                    current_url = ""
                if self._is_auth_login_page(current_url):
                    error_texts = self._get_login_error_texts()
                    if error_texts:
                        self.logger.warning(f"滑块后回到登录页，错误提示: {error_texts}")
                    self.logger.warning(f"滑块拖拽第 {attempt} 次未通过验证")
                else:
                    self.logger.warning(f"滑块拖拽第 {attempt} 次未能在 10 秒内确认结果")

            except Exception as e:
                self.logger.error(f"滑块拖拽第 {attempt} 次出错: {e}")

            # 重试前等待
            if attempt < max_retries:
                time.sleep(1)

        self.logger.error(f"滑块验证 {max_retries} 次尝试均失败")
        return False

    def handle_slider_verification(self, max_rounds=3):
        """
        处理滑块验证：等待滑块出现 → 多轮重试（检测缺口 → 拖拽）。
        注意：登录按钮已由 handle_captcha() 点击，此处不再重复点击。
        每轮重试会重新截取canvas、重新检测缺口、重新拖拽。
        返回 True 表示验证通过，False 表示验证失败。
        """
        try:
            self.logger.info("开始处理滑块验证...")

            # 等待滑块验证出现（最多 5 秒）
            slider_appeared = False
            for _ in range(10):
                time.sleep(0.5)
                try:
                    slider_div = self.driver.find_element(By.ID, "sliderDiv")
                    if slider_div.is_displayed():
                        slider_appeared = True
                        break
                except NoSuchElementException:
                    pass
                try:
                    slider_container = self.driver.find_element(By.CSS_SELECTOR, ".sliderContainer")
                    if slider_container.is_displayed():
                        slider_appeared = True
                        break
                except NoSuchElementException:
                    pass

            if not slider_appeared:
                self.logger.warning("未检测到滑块验证弹出，可能无需验证")
                return True

            time.sleep(1)

            # 多轮重试：每轮重新截取canvas、检测缺口、拖拽
            for round_num in range(1, max_rounds + 1):
                self.logger.info(f"滑块验证第 {round_num}/{max_rounds} 轮尝试")

                # 截取 canvas 并检测缺口
                img, dom_width, dom_height = self.capture_slider_canvas()
                if not img:
                    self.logger.warning(f"第 {round_num} 轮未能截取滑块 canvas")
                    if round_num < max_rounds:
                        time.sleep(1)
                        continue
                    else:
                        self.logger.error("滑块验证所有轮次均未能截取 canvas")
                        return False

                offset_x = self.detect_slider_gap(img, dom_width)
                if offset_x is None:
                    self.logger.warning(f"第 {round_num} 轮滑块缺口检测失败")
                    if round_num < max_rounds:
                        time.sleep(1)
                        continue
                    else:
                        self.logger.error("滑块验证所有轮次均缺口检测失败")
                        return False

                # 执行拖拽（带自动重试）
                if self.perform_slider_drag(offset_x):
                    self.logger.info(f"滑块验证第 {round_num} 轮成功")
                    return True
                else:
                    self.logger.warning(f"第 {round_num} 轮滑块拖拽失败")
                    if round_num < max_rounds:
                        time.sleep(1)
                        continue

            self.logger.error(f"滑块验证 {max_rounds} 轮尝试均失败")
            return False

        except Exception as e:
            self.logger.error(f"处理滑块验证时出错: {e}")
            return False

    def handle_captcha(self):
        """
        统一验证处理入口：
        1. 先检测页面上是否有传统验证码（captchaImg）→ 有则走 OCR 流程
        2. 没有传统验证码 → 点击登录按钮
        3. 点击登录后检测是否弹出滑块验证 → 有则走滑块流程
        4. 都没有 → 无需验证，直接等待登录成功
        """
        # 第一步：检测页面上是否有传统验证码（登录前可见）
        vtype = self.detect_verification_type()
        self.logger.info(f"登录前验证方式检测: {vtype}")

        if vtype == 'captcha':
            # 传统验证码：走原有 OCR 流程
            return self._handle_captcha_ocr()

        # 第二步：没有传统验证码，先点击登录按钮
        self.logger.info("未检测到传统验证码，点击登录按钮...")
        if not self.click_login_button():
            self.logger.error("点击登录按钮失败")
            return False

        # 第三步：点击登录后等待 2 秒，再检测是否弹出滑块验证
        time.sleep(2)
        vtype_after = self.detect_verification_type()
        self.logger.info(f"登录后验证方式检测: {vtype_after}")

        if vtype_after == 'slider':
            # 滑块验证弹出，处理滑块
            return self.handle_slider_verification()

        # 第四步：没有滑块，说明无需验证，等待登录成功
        self.logger.info("未检测到滑块验证，等待登录成功...")
        return self.wait_for_login_success()

    def _handle_captcha_ocr(self):
        """处理传统验证码（两层嵌套重试：页面刷新 + 同图多次 OCR）"""
        try:
            self.logger.info("开始处理传统验证码（两层嵌套重试）...")
            outer_max = max(1, int(self.captcha_retry_count))
            inner_max = 3  # 同一验证码图片下的 OCR 尝试次数
            last_captcha_img = None

            for outer in range(outer_max):
                self.logger.info(f"外层页面重试 {outer + 1}/{outer_max}")

                # 外层：重新加载或刷新页面，并填写用户名密码
                try:
                    if outer == 0:
                        # 假设 run() 已经打开了页面，但仍确保表单加载完毕
                        if not self.wait_for_login_form():
                            self.logger.warning("登录表单未就绪，尝试刷新页面")
                            self.driver.refresh()
                            time.sleep(2)
                            if not self.wait_for_login_form():
                                self.logger.warning("刷新后登录表单仍未加载，跳过本轮外层重试")
                                continue
                    else:
                        # 后续外层尝试直接刷新页面
                        try:
                            self.driver.refresh()
                        except Exception as e:
                            self.logger.warning(f"刷新页面失败: {e}")
                        time.sleep(2)
                        if not self.wait_for_login_form():
                            self.logger.warning("刷新后登录表单加载失败，跳过本轮外层重试")
                            continue

                    if not self.fill_login_form():
                        self.logger.warning("填写登录表单失败，跳过本轮外层重试")
                        continue
                    # 适当等待，避免在刷新页面后立刻高频请求验证码
                    time.sleep(1)
                    # 测试模式：每轮外层重试后，保存当前登录表单页快照
                    self.save_page_snapshot(f"10_outer{outer + 1}_form_filled")
                except Exception as e:
                    self.logger.warning(f"准备登录表单时出错: {e}")
                    continue

                # 获取当前页面上的验证码图片
                prev_elem, captcha_img = self.capture_captcha_image()
                last_captcha_img = captcha_img
                if not captcha_img:
                    self.logger.info("未检测到验证码图片，可能无需验证码，直接尝试点击登录按钮")
                    if self.click_login_button():
                        # 后续由 wait_for_login_success 判断是否真正登录成功
                        return True
                    else:
                        self.logger.error("未检测到验证码图片但点击登录按钮失败")
                        continue

                # 保存验证码图片用于调试（只保存当前外层的一张）
                captcha_path_for_outer = None
                if self.save_captcha_images:
                    try:
                        # 1) 仍然保存一份统一的调试文件
                        debug_path = os.path.join(os.path.dirname(__file__), '..', 'data', 'captcha_debug.png')
                        captcha_img.save(debug_path)
                        self.logger.info(f"验证码图片已保存到 {debug_path}")

                        # 2) 额外保存到 workflow 专用目录，并在识别成功后按验证码结果重命名
                        if not self.qr_pics_dir:
                            base_dir = os.path.join(os.path.dirname(__file__), '..', 'data')
                            self.qr_pics_dir = os.path.join(base_dir, 'captcha_workflow')
                            os.makedirs(self.qr_pics_dir, exist_ok=True)

                        filename = f"captcha_outer{outer + 1}.png"
                        captcha_path_for_outer = os.path.join(self.qr_pics_dir, filename)
                        captcha_img.save(captcha_path_for_outer)
                        self.logger.info(f"验证码图片已保存到 {captcha_path_for_outer}")
                        # 测试模式：保存当前页面快照，包含验证码和错误提示区域
                        self.save_page_snapshot(f"11_outer{outer + 1}_captcha_page")
                    except Exception as e:
                        self.logger.warning(f"保存验证码图片失败: {e}")

                # 内层：对同一张验证码图片进行多次 OCR 识别
                for inner in range(inner_max):
                    self.logger.info(f"验证码识别（同一图片）尝试 {inner + 1}/{inner_max}，外层 {outer + 1}/{outer_max}")
                    captcha_text = self.recognize_captcha(captcha_img)

                    if not captcha_text:
                        self.logger.info("本次识别无有效结果，继续内层尝试")
                        continue

                    if len(captcha_text) != 4:
                        self.logger.info(f"识别结果长度不是4: {captcha_text!r}, len={len(captcha_text)}")
                        continue

                    # 在识别出有效的 4 位验证码后，将本轮外层截图重命名为“验证码结果.png”
                    if captcha_path_for_outer and os.path.exists(captcha_path_for_outer):
                        try:
                            safe_text = re.sub(r"[^A-Za-z0-9]", "", str(captcha_text).strip()).upper() or "UNKNOWN"
                            base_name = f"{safe_text}.png"
                            target_path = os.path.join(self.qr_pics_dir, base_name)
                            # 若已存在同名文件，则添加序号避免覆盖
                            if os.path.exists(target_path):
                                idx = 2
                                while os.path.exists(os.path.join(self.qr_pics_dir, f"{safe_text}_{idx}.png")):
                                    idx += 1
                                target_path = os.path.join(self.qr_pics_dir, f"{safe_text}_{idx}.png")
                            os.replace(captcha_path_for_outer, target_path)
                            self.logger.info(f"已将验证码图片重命名为: {target_path}")
                            # 更新路径，避免后续误用旧路径
                            captcha_path_for_outer = target_path
                        except Exception as e:
                            self.logger.warning(f"重命名验证码图片为识别结果时出错: {e}")

                    # 仅当结果为4个字符时，才填写并尝试登录
                    # 测试模式：填写验证码前保存一张快照
                    self.save_page_snapshot(f"12_outer{outer + 1}_inner{inner + 1}_before_fill_captcha")

                    if not self.fill_captcha(captcha_text):
                        self.logger.warning("验证码填写失败，结束当前外层重试，准备重新加载页面")
                        break

                    # 测试模式：填写验证码后（尚未点击登录）再保存一张快照
                    self.save_page_snapshot(f"13_outer{outer + 1}_inner{inner + 1}_after_fill_captcha")

                    # 填写完验证码后稍作停顿，再点击登录，减缓请求节奏
                    time.sleep(1)

                    self.logger.info("验证码填写完成，点击登录按钮...")
                    if not self.click_login_button():
                        self.logger.warning("点击登录按钮失败，结束当前外层重试，准备重新加载页面")
                        break

                    # 登录按钮已点击，检查是否存在无效验证码提示
                    time.sleep(4)
                    try:
                        # 测试模式：点击登录后保存页面快照，便于对比错误提示
                        self.save_page_snapshot(f"14_outer{outer + 1}_inner{inner + 1}_after_login_click")
                        # 统一使用 has_captcha_error，兼容中英文提示
                        if self.has_captcha_error():
                            self.logger.warning("检测到验证码错误提示，将重新加载页面获取新验证码")
                            # 结束当前外层，进入下一轮 outer（刷新页面由外层完成）
                            break
                        else:
                            self.logger.info("未检测到验证码错误提示，验证码可能通过")
                            return True
                    except Exception as e:
                        self.logger.warning(f"检测验证码错误状态时出错: {e}")
                        # 保守起见视为验证码已通过，等待后续登录成功判断
                        return True

                # 内层循环结束仍未成功登录，则继续下一轮外层重试（刷新页面并获取新的验证码）

                # 在外层重试之间增加等待时间，避免频繁请求触发风控
                if outer < outer_max - 1:
                    self.logger.info("本轮登录未成功，等待 5 秒后进行下一轮验证码重试...")
                    time.sleep(5)

            # 自动识别失败，优先判断当前环境是否允许手动输入
            import sys
            if not sys.stdin.isatty():
                # GitHub Actions 等非交互环境下，无法手动输入验证码，直接结束本次尝试
                self.logger.error("自动验证码识别失败，且当前为非交互环境，无法手动输入验证码，本次监控流程失败")
                return False

            # 仅在本地交互环境中提供手动输入选项
            self.logger.warning("自动验证码识别失败，请手动输入")
            captcha_img = last_captcha_img
            try:
                if not self.headless_mode and captcha_img:
                    captcha_img.show()
                    self.logger.info("验证码图片已显示，请查看")
            except Exception as e:
                self.logger.warning(f"无法显示验证码图片: {e}")
            manual_captcha = input("请手动输入验证码: ").strip()
            if manual_captcha:
                self.fill_login_form()
                if self.fill_captcha(manual_captcha):
                    if self.click_login_button():
                        time.sleep(2)
                        try:
                            if self.has_captcha_error():
                                self.logger.error("手动验证码也无效")
                                return False
                            else:
                                self.logger.info("手动验证码通过")
                                return True
                        except Exception as e:
                            self.logger.warning(f"检测验证码错误状态时出错: {e}")
                            return True
                    else:
                        self.logger.error("手动验证码填写后点击登录失败")
                        return False
                else:
                    self.logger.error("手动验证码填写失败")
                    return False
            else:
                self.logger.warning("未输入验证码")
                return False
        except Exception as e:
            self.logger.error(f"处理验证码时出错: {e}")
            return False
    
    def click_login_button(self):
        """点击登录按钮"""
        try:
            self.logger.info("查找并点击登录按钮...")
            login_button = None

            # 1) 优先按 id 查找（兼容 <a id="login_submit">）
            # 页面中可能存在多个同 ID 的登录按钮（隐藏模板 + 可见副本），只取可见的那个
            try:
                for btn in self.driver.find_elements(By.ID, "login_submit"):
                    if btn.is_displayed() and btn.is_enabled():
                        login_button = btn
                        self.logger.info("通过 ID=login_submit 找到可见的登录按钮")
                        break
            except Exception as e:
                self.logger.warning(f"通过 ID 查找登录按钮出错: {e}")

            # 2) 若未找到，再按你提供的 XPath 规则查找第一个匹配的 <a>
            if login_button is None:
                try:
                    btns = self.driver.find_elements(By.XPATH, "(//a[@id='login_submit'])[1]")
                    if btns:
                        btn = btns[0]
                        if btn.is_displayed() and btn.is_enabled():
                            login_button = btn
                            self.logger.info("通过 XPath (//a[@id='login_submit'])[1] 找到登录按钮")
                except Exception as e:
                    self.logger.warning(f"通过 XPath 查找登录按钮出错: {e}")

            # 3) 仍未找到则回退到旧的 CSS 选择器
            if login_button is None:
                try:
                    btn = self.driver.find_element(By.CSS_SELECTOR, "button.auth_login_btn.primary.full_width")
                    if btn.is_displayed() and btn.is_enabled():
                        login_button = btn
                        self.logger.info("通过旧 CSS 选择器找到登录按钮")
                except NoSuchElementException:
                    pass

            if login_button is None:
                self.logger.error("未找到登录按钮（ID/XPath/CSS 均未命中）")
                return False

            try:
                login_button.click()
                self.logger.info("已点击登录按钮")
                time.sleep(5)  # 等待登录处理
                return True
            except Exception as e:
                self.logger.error(f"点击登录按钮时发生异常: {e}")
                return False
            
        except Exception as e:
            self.logger.error(f"点击登录按钮时出错: {e}")
            return False

    def has_captcha_error(self):
        """检测当前页面是否存在与验证码相关的错误提示。

        兼容旧版中文提示（“无效的验证码”、“验证码错误”）和新版英文提示
        （例如 “Verification code error”、“Invalid verification code”）。
        """
        try:
            keywords_cn = ["无效的验证码", "验证码错误"]
            keywords_en = ["verification code error", "invalid verification code"]

            # 优先检查常见错误提示元素
            candidate_elements = []
            # 旧版统一认证错误提示元素（auto 脚本原有逻辑）
            try:
                candidate_elements.append(self.driver.find_element(By.ID, "msg1"))
            except NoSuchElementException:
                pass
            try:
                candidate_elements.append(self.driver.find_element(By.ID, "captchaErrorTip"))
            except NoSuchElementException:
                pass
            try:
                candidate_elements.append(self.driver.find_element(By.ID, "formErrorTip"))
            except NoSuchElementException:
                pass
            try:
                candidate_elements.extend(self.driver.find_elements(By.CLASS_NAME, "form-errorTip"))
            except Exception:
                pass

            for elem in candidate_elements:
                try:
                    if not elem:
                        continue
                    text = (elem.text or "") + " " + (elem.get_attribute("title") or "")
                    text_stripped = text.strip()
                    text_lower = text_stripped.lower()

                    if any(kw in text_stripped for kw in keywords_cn):
                        self.logger.info(f"检测到中文验证码错误提示: {text_stripped!r}")
                        return True
                    if any(kw in text_lower for kw in keywords_en):
                        self.logger.info(f"检测到英文验证码错误提示: {text_stripped!r}")
                        return True
                except Exception:
                    continue

            return False
        except Exception as e:
            self.logger.warning(f"检测验证码错误提示时出错: {e}")
            return False
    
    def wait_for_login_success(self):
        """等待登录成功（严格判断 host/path，避免被 service 查询参数误判）"""
        try:
            self.logger.info("等待登录成功...")
            # 最多等待 15 秒，直到真正进入 epay 电费页
            try:
                WebDriverWait(self.driver, 15).until(
                    lambda d: self._is_electric_page(d.current_url)
                )
            except Exception:
                # 未在预期时间内跳转到电费页面，检查当前 URL
                try:
                    current_url = self.driver.current_url or ""
                except Exception:
                    current_url = ""

                # 仍然停留在统一认证登录页，视为登录失败
                if self._is_auth_login_page(current_url):
                    self.logger.error(f"仍停留在统一认证登录页，当前 URL: {current_url}")
                    error_texts = self._get_login_error_texts()
                    if error_texts:
                        self.logger.error(f"登录页错误提示: {error_texts}")
                    if self.has_captcha_error():
                        self.logger.error("登录失败可能由验证码错误导致")
                    return False

                # 其他情况：可能跳转到了中间页面，记录但仍尝试继续
                self.logger.info(f"页面已跳转到: {current_url}")
                return True

            # 成功跳转到电费页面
            self.logger.info(f"检测到已跳转到电费页面: {self.driver.current_url}")
            return True

        except Exception as e:
            self.logger.error(f"等待登录成功时出错: {e}")
            return False
    
    def click_recharge_button(self):
        """点击'去充值'按钮"""
        try:
            self.logger.info("查找'去充值'按钮...")
            recharge_button = None

            # 1) 优先按文本内容查找包含“去充值”的可点击元素
            try:
                candidates = self.driver.find_elements(By.XPATH, "//*[contains(text(),'去充值')]")
                visible = [el for el in candidates if el.is_displayed() and el.is_enabled()]
                if visible:
                    recharge_button = visible[0]
                    self.logger.info("通过文本包含 '去充值' 找到充值按钮")
            except Exception as e:
                self.logger.warning(f"通过文本查找'去充值'按钮出错: {e}")

            # 2) 若未找到，则回退到原先的 CSS 选择器 div.footer
            if recharge_button is None:
                try:
                    btn = self.driver.find_element(By.CSS_SELECTOR, "div.footer")
                    if btn.is_displayed() and btn.is_enabled():
                        recharge_button = btn
                        self.logger.info("通过 CSS 选择器 div.footer 找到充值按钮")
                except NoSuchElementException:
                    self.logger.warning("通过 CSS 选择器未找到'去充值'按钮 div.footer")

            if recharge_button is None:
                self.logger.error("未找到可点击的'去充值'按钮")
                return False

            try:
                recharge_button.click()
                self.logger.info("已点击充值按钮")
                time.sleep(3)
                return True
            except Exception as e:
                self.logger.error(f"点击充值按钮时发生异常: {e}")
                return False
            
        except Exception as e:
            self.logger.error(f"点击充值按钮时出错: {e}")
            return False
    
    def extract_remaining_electricity(self):
        """提取剩余电量信息"""
        try:
            self.logger.info("开始提取剩余电量信息...")
            
            # 方法1：使用精确的CSS选择器查找电量信息
            try:
                electricity_element = self.driver.find_element(By.CSS_SELECTOR, "span.fl")
                if (electricity_element):
                    text = electricity_element.text
                    self.logger.info("找到电量信息元素（已省略具体文本以保护隐私）")
                    
                    # 使用正则表达式提取数字
                    pattern = r'剩余电量[：:]\s*(\d+(?:\.\d+)?)\s*度'
                    match = re.search(pattern, text)
                    if match:
                        remaining_electricity = float(match.group(1))
                        self.logger.info(f"成功提取剩余电量: {remaining_electricity} 度")
                        return remaining_electricity
                    else:
                        self.logger.warning("未在元素中找到标准格式的电量信息")
                else:
                    self.logger.warning("未找到电量信息元素")
                    
            except NoSuchElementException:
                self.logger.warning("未找到电量信息元素，尝试其他方法...")
            
            # 方法2：查找包含电量的i标签
            try:
                electricity_i = self.driver.find_element(By.CSS_SELECTOR, "span.fl i")
                if electricity_i:
                    text = electricity_i.text
                    self.logger.info("找到 i 标签中的电量信息（已省略具体文本）")
                    
                    # 提取数字
                    pattern = r'(\d+(?:\.\d+)?)\s*度'
                    match = re.search(pattern, text)
                    if match:
                        remaining_electricity = float(match.group(1))
                        self.logger.info(f"从i标签中提取剩余电量: {remaining_electricity} 度")
                        return remaining_electricity
                    else:
                        self.logger.warning("i标签中未找到标准格式的电量信息")
                        
                self.logger.warning("未找到i标签中的电量信息")

            except NoSuchElementException:
                self.logger.warning("未找到i标签中的电量信息，尝试其他方法...")
            
            # 方法3：在页面源码中查找
            page_source = self.driver.page_source
            self.logger.info("在页面源码中查找电量信息...")
            
            # 查找包含电量的HTML结构
            patterns = [
                r'剩余电量[：:]\s*<i>(\d+(?:\.\d+)?)度</i>',  # 匹配HTML结构
                r'剩余电量[：:]\s*(\d+(?:\.\d+)?)\s*度',      # 匹配纯文本
                r'电量[：:]\s*(\d+(?:\.\d+)?)\s*度',          # 简化匹配
                r'<i>(\d+(?:\.\d+)?)度</i>'                  # 直接匹配i标签
            ]
            
            for pattern in patterns:
                match = re.search(pattern, page_source)
                if match:
                    remaining_electricity = float(match.group(1))
                    self.logger.info(f"从页面源码中提取到剩余电量: {remaining_electricity} 度")
                    return remaining_electricity
            
            # 方法4：查找所有包含"度"的元素
            try:
                elements_with_degree = self.driver.find_elements(By.XPATH, "//*[contains(text(), '度')]")
                for element in elements_with_degree:
                    text = element.text
                    self.logger.info("找到包含 '度' 的元素（已省略具体文本）")
                    
                    # 尝试提取数字
                    pattern = r'(\d+(?:\.\d+)?)\s*度'
                    match = re.search(pattern, text)
                    if match:
                        remaining_electricity = float(match.group(1))
                        self.logger.info(f"从元素中提取剩余电量: {remaining_electricity} 度")
                        return remaining_electricity
                        
            except Exception as e:
                self.logger.warning(f"查找包含'度'的元素时出错: {e}")
            
            self.logger.warning("未能提取到剩余电量信息")
            return None
            
        except Exception as e:
            self.logger.error(f"提取剩余电量时出错: {e}")
            return None
    
    def save_data(self, remaining_electricity):
        """保存数据到文件"""
        try:
            if remaining_electricity is None:
                self.logger.warning("没有电量数据可保存")
                return

            # 构造数据
            data = {
                # 数据时间使用北京时间并包含时区信息（如果可用）
                "timestamp": (datetime.now(BEIJING_TZ).replace(tzinfo=None).isoformat() if BEIJING_TZ else datetime.now().isoformat()),
                "remaining_electricity": remaining_electricity,
                "unit": "度"
            }

            # 保存为json
            json_path = os.path.join(os.path.dirname(__file__), '..', 'data', 'electricity_data.json')
            with open(json_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(data, ensure_ascii=False) + "\n")

            # 重新从json文件读取所有数据，生成csv（字段顺序为time,num,unit）
            import csv
            csv_path = os.path.join(os.path.dirname(__file__), '..', 'data', 'electricity_data.csv')
            rows = []
            with open(json_path, "r", encoding="utf-8") as jf:
                for line in jf:
                    try:
                        item = json.loads(line)
                        rows.append({
                            "time": item.get("timestamp"),
                            "num": item.get("remaining_electricity"),
                            "unit": item.get("unit")
                        })
                    except Exception:
                        continue
            # 用 pandas 统一时间戳格式
            import pandas as pd
            df = pd.DataFrame(rows)
            # 统一解析为 Asia/Shanghai 时区（先解析，后去除时区）
            df["time"] = pd.to_datetime(df["time"], errors="coerce")
            # 确保在读取 CSV 文件后，时间列的时区信息被正确处理
            df['time'] = pd.to_datetime(df['time'], errors='coerce')
            if df['time'].dt.tz is not None:
                df['time'] = df['time'].dt.tz_localize(None)
            # 如果有时区，先转为 Asia/Shanghai，再去除时区
            if df["time"].dt.tz is None or str(df["time"].dt.tz) == "None":
                df["time"] = df["time"].dt.tz_localize("Asia/Shanghai", ambiguous='NaT', nonexistent='NaT')
            else:
                df["time"] = df["time"].dt.tz_convert("Asia/Shanghai")
            # 去除时区信息
            df["time"] = df["time"].dt.tz_localize(None)
            # 格式化为 "YYYY-MM-DDTHH:MM:SS.ssssss"（无时区）
            df["time"] = df["time"].dt.strftime('%Y-%m-%dT%H:%M:%S.%f')
            # 写回 CSV
            df.to_csv(csv_path, index=False, header=True, columns=["time", "num", "unit"])

            self.logger.info(f"数据已保存: {remaining_electricity} 度")

            # 生成网页版类似的曲线图并保存为PNG
            try:
                
                csv_path = os.path.join(os.path.dirname(__file__), '..', 'data', 'electricity_data.csv')
                png_path = os.path.join(os.path.dirname(__file__), '..', 'data', 'electricity_trend.png')
                df = pd.read_csv(csv_path)
                try:
                    df['time'] = pd.to_datetime(df['time'], format='ISO8601')
                except Exception:
                    df['time'] = pd.to_datetime(df['time'], errors='coerce')
                df_sorted = df.sort_values('time')

                # 确保所有时间点的时区信息被正确移除
                df_sorted['time'] = pd.to_datetime(df_sorted['time'], errors='coerce')
                if df_sorted['time'].dt.tz is not None:
                    df_sorted['time'] = df_sorted['time'].dt.tz_localize(None)

                # 设置深色科技感风格
                plt.style.use('dark_background')
                fig, ax = plt.subplots(figsize=(9, 4), dpi=200)
                fig.patch.set_facecolor('#141e30')
                ax.set_facecolor('#0a1428')

                # 线条和点的颜色
                line_color = '#1de9b6'
                marker_color = '#00eaff'
                grid_color = 'rgba(29,233,182,0.15)'
                grid_color = (29/255, 233/255, 182/255, 0.15)
                font_color = '#b2e6ff'
                title_color = '#00eaff'

                # 绘制曲线和点
                ax.plot(df_sorted['time'], df_sorted['num'],
                        color=line_color, linewidth=2.5, marker='o', markersize=6,
                        markerfacecolor=marker_color, markeredgewidth=2, markeredgecolor=marker_color, zorder=3)

                # 设置标题和标签（不指定 fontname，使用 rcParams 中配置的字体）
                ax.set_title('电量变化曲线', fontsize=18, color=title_color, pad=18, fontweight='bold')
                ax.set_xlabel('时间', fontsize=13, color=font_color, labelpad=10)
                ax.set_ylabel('剩余电量 (度)', fontsize=13, color=font_color, labelpad=10)

                # 坐标轴刻度
                ax.tick_params(axis='x', colors=font_color, labelsize=10, rotation=30)
                ax.tick_params(axis='y', colors=font_color, labelsize=10)
                ax.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m-%d %H:%M'))
                ax.xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=8))
                ax.yaxis.set_major_locator(MaxNLocator(integer=True))

                # 虚线网格
                ax.grid(True, which='major', axis='both', linestyle='--', linewidth=1, color=grid_color, alpha=1)

                # 去除顶部和右侧边框
                ax.spines['top'].set_visible(False)
                ax.spines['right'].set_visible(False)
                for spine in ['bottom', 'left']:
                    ax.spines[spine].set_color(font_color)
                    ax.spines[spine].set_linewidth(1.2)

                # 使用初始化时配置的字体回退列表
                # 自动检测当前系统可用字体，优先使用已安装的中文字体
                import matplotlib.font_manager as fm
                preferred_fonts = [
                    'Noto Sans CJK SC',
                    'WenQuanYi Micro Hei',
                    'WenQuanYi Zen Hei',
                    'DejaVu Sans',
                    'Microsoft YaHei',
                    'Segoe UI',
                    'Arial Unicode MS',
                    'Noto Sans CJK JP',
                    'Noto Sans',
                    'SimHei',
                    'STHeiti',
                    'Heiti SC',
                    'Arial'
                ]
                for font in preferred_fonts:
                    try:
                        fpath = fm.findfont(font, fallback_to_default=True)
                        if fpath and os.path.exists(fpath):
                            ax.set_title(ax.get_title(), fontname=font)
                            ax.set_xlabel(ax.get_xlabel(), fontname=font)
                            ax.set_ylabel(ax.get_ylabel(), fontname=font)
                            break
                    except Exception:
                        continue

                # 图例（可选）
                # ax.legend(['剩余电量'], loc='upper right', fontsize=11, facecolor='#141e30', edgecolor='none', labelcolor=font_color)

                # 调整边距
                plt.tight_layout(rect=[0, 0, 1, 0.97])
                plt.savefig(png_path, facecolor=fig.get_facecolor(), bbox_inches='tight')
                plt.close(fig)
                self.logger.info(f"电量变化曲线图已保存到: {png_path}")
            except Exception as e:
                self.logger.warning(f"生成电量曲线图PNG失败: {e}")

            # 生成最近20次电量变化的曲线图并保存为PNG
            self.generate_recent_20_changes_plot(df_sorted)

        except Exception as e:
            self.logger.error(f"保存数据时出错: {e}")

    def send_email_alert_if_needed(self, remaining_electricity):
        """当剩余电量低于阈值时发送邮件提醒。

        阈值从配置文件中读取（单位：度），默认值为：
        - alert_threshold_warn: 200
        - alert_threshold_high: 10
        - alert_threshold_critical: 5

        邮件相关配置通过环境变量提供（建议在 GitHub Secrets 中设置）：
        - EMAIL_SMTP_HOST
        - EMAIL_SMTP_PORT
        - EMAIL_SMTP_USER
        - EMAIL_SMTP_PASSWORD
        - EMAIL_FROM
        - EMAIL_TO  （多个收件人使用英文逗号分隔）
        """
        try:
            if remaining_electricity is None:
                self.logger.info("当前无剩余电量数据，不发送邮件")
                return

            if not getattr(self, "enable_email_alert", True):
                self.logger.info("配置中已关闭邮件告警（enable_email_alert = false），不发送邮件")
                return

            level = None
            subject_prefix = ""
            warn_th = self.alert_threshold_warn
            high_th = self.alert_threshold_high
            critical_th = self.alert_threshold_critical

            if remaining_electricity < critical_th:
                level = "critical"
                subject_prefix = f"[紧急] 电费电量低于 {critical_th} 度"
            elif remaining_electricity < high_th:
                level = "high"
                subject_prefix = f"[重要] 电费电量低于 {high_th} 度"
            elif remaining_electricity < warn_th:
                level = "warn"
                subject_prefix = f"[提醒] 电费电量低于 {warn_th} 度"

            if not level:
                self.logger.info(f"当前剩余电量 {remaining_electricity} 度，高于告警阈值 {warn_th} 度，不发送邮件")
                return

            smtp_host = os.environ.get("EMAIL_SMTP_HOST")
            smtp_port = os.environ.get("EMAIL_SMTP_PORT")
            smtp_user = os.environ.get("EMAIL_SMTP_USER")
            smtp_password = os.environ.get("EMAIL_SMTP_PASSWORD")
            email_from = os.environ.get("EMAIL_FROM")
            email_to = os.environ.get("EMAIL_TO")

            if not (smtp_host and smtp_port and smtp_user and smtp_password and email_from and email_to):
                self.logger.warning("邮件提醒未配置完整的 SMTP 环境变量，跳过发送邮件")
                return

            try:
                port_int = int(smtp_port)
            except Exception:
                self.logger.warning(f"EMAIL_SMTP_PORT 无法解析为整数: {smtp_port}")
                return

            # 构造邮件内容
            now = datetime.now(BEIJING_TZ) if BEIJING_TZ else datetime.now()
            now_str = now.strftime("%Y-%m-%d %H:%M:%S")
            subject = f"{subject_prefix} - 当前 {remaining_electricity:.2f} 度"
            body_lines = [
                f"南京大学电费监控提醒：",
                "",
                f"当前测得剩余电量：{remaining_electricity:.2f} 度",
                "",
                "提醒阈值：",
                f"  - 一般提醒：低于 {warn_th} 度",
                f"  - 重要提醒：低于 {high_th} 度",
                f"  - 紧急提醒：低于 {critical_th} 度",
                "",
                f"触发等级：{level}",
                f"监控时间：{now_str}",
            ]

            # 如果在 GitHub Actions 环境中，附加运行信息
            try:
                github_run_id = os.environ.get("GITHUB_RUN_ID")
                github_repo = os.environ.get("GITHUB_REPOSITORY")
                github_server_url = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
                if github_run_id and github_repo:
                    run_url = f"{github_server_url}/{github_repo}/actions/runs/{github_run_id}"
                    body_lines.append("")
                    body_lines.append(f"本次 GitHub Actions 运行详情：{run_url}")
            except Exception:
                pass

            body = "\n".join(body_lines)

            # 先准备 HTML 正文和可选的内嵌图片，再统一构造 MIME 结构，避免访问私有属性
            html_body = body.replace("\n", "<br>")
            html_body_final = html_body
            inline_image_part = None

            # 尝试将最近20次电费曲线图以内嵌方式加入 HTML
            try:
                base_dir = os.path.join(os.path.dirname(__file__), "..", "data")
                img_path = os.path.join(base_dir, "recent_20_changes.png")
                if os.path.exists(img_path):
                    with open(img_path, "rb") as f:
                        img_data = f.read()

                    html_body_final = html_body + "<br><br><img src=\"cid:recent20\" alt=\"最近20次电费变化曲线\">"

                    img = MIMEImage(img_data, _subtype="png")
                    img.add_header("Content-ID", "<recent20>")
                    img.add_header("Content-Disposition", "inline; filename=recent_20_changes.png")
                    inline_image_part = img
                    self.logger.info(f"已将最近20次电费曲线图以内嵌方式添加到邮件: {img_path}")
                else:
                    self.logger.warning("未找到 recent_20_changes.png，邮件将仅发送文本内容")
            except Exception as e:
                self.logger.warning(f"内嵌 recent_20_changes.png 时出错，将仅发送文本/HTML 邮件: {e}")

            # 构造支持内嵌图片的邮件：multipart/related + alternative（纯文本 + HTML）
            msg = MIMEMultipart("related")
            msg["Subject"] = subject
            msg["From"] = email_from
            msg["To"] = email_to

            alt = MIMEMultipart("alternative")
            msg.attach(alt)

            # 纯文本版本
            text_part = MIMEText(body, "plain", "utf-8")
            alt.attach(text_part)

            # HTML 版本（根据是否成功加载图片选择 html_body 或 html_body_final）
            html_part = MIMEText(html_body_final, "html", "utf-8")
            alt.attach(html_part)

            # 如果准备好了内嵌图片，则附加到最外层 related
            if inline_image_part is not None:
                msg.attach(inline_image_part)

            # 支持 465（SSL）和其他端口（STARTTLS）
            if port_int == 465:
                server = smtplib.SMTP_SSL(smtp_host, port_int, timeout=20)
            else:
                server = smtplib.SMTP(smtp_host, port_int, timeout=20)
            try:
                if port_int != 465:
                    server.starttls()
                server.login(smtp_user, smtp_password)
                to_list = [addr.strip() for addr in email_to.split(";") if addr.strip()]
                if not to_list:
                    to_list = [addr.strip() for addr in email_to.split(",") if addr.strip()]
                if not to_list:
                    self.logger.warning("EMAIL_TO 解析后为空，无法发送邮件")
                    return
                server.sendmail(email_from, to_list, msg.as_string())
                self.logger.info(f"电量低于阈值（{remaining_electricity:.2f} 度），已发送邮件提醒到: {to_list}")
            finally:
                try:
                    server.quit()
                except Exception:
                    pass

        except Exception as e:
            # 邮件发送失败不应影响主流程，只记录错误
            self.logger.error(f"发送电量提醒邮件时出错: {e}")

    def generate_recent_20_changes_plot(self, df_sorted):
        """Generate and save the recent 20 changes plot as a PNG image."""
        try:
            # 设置深色科技感风格
            plt.style.use('dark_background')
            fig, ax = plt.subplots(figsize=(9, 4), dpi=200)
            fig.patch.set_facecolor('#141e30')
            ax.set_facecolor('#0a1428')

            # 线条和点的颜色
            line_color = '#ff4500'
            marker_color = '#ff6347'
            grid_color = (255/255, 69/255, 0/255, 0.15)
            font_color = '#ff6347'
            title_color = '#ff4500'

            # 获取最近20次数据
            recent_20 = df_sorted.tail(20)

            # 确保最近20次数据的时间列时区信息被正确移除
            recent_20['time'] = pd.to_datetime(recent_20['time'], errors='coerce')
            if recent_20['time'].dt.tz is not None:
                recent_20['time'] = recent_20['time'].dt.tz_localize(None)

            # 绘制曲线和点
            ax.plot(recent_20['time'], recent_20['num'],
                    color=line_color, linewidth=2.5, marker='o', markersize=6,
                    markerfacecolor=marker_color, markeredgewidth=2, markeredgecolor=marker_color, zorder=3)

            # 设置标题和标签（不指定 fontname，使用 rcParams 中配置的字体）
            ax.set_title('最近20次电量变化曲线', fontsize=18, color=title_color, pad=18, fontweight='bold')
            ax.set_xlabel('时间', fontsize=13, color=font_color, labelpad=10)
            ax.set_ylabel('剩余电量 (度)', fontsize=13, color=font_color, labelpad=10)

            # 坐标轴刻度
            ax.tick_params(axis='x', colors=font_color, labelsize=10, rotation=30)
            ax.tick_params(axis='y', colors=font_color, labelsize=10)
            ax.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m-%d %H:%M'))
            ax.xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=8))
            ax.yaxis.set_major_locator(MaxNLocator(integer=True))

            # 虚线网格
            ax.grid(True, which='major', axis='both', linestyle='--', linewidth=1, color=grid_color, alpha=1)

            # 去除顶部和右侧边框
            ax.spines['top'].set_visible(False)
            ax.spines['right'].set_visible(False)
            for spine in ['bottom', 'left']:
                ax.spines[spine].set_color(font_color)
                ax.spines[spine].set_linewidth(1.2)

            # 使用初始化时配置的字体回退列表
            # 自动检测当前系统可用字体，优先使用已安装的中文字体
            import matplotlib.font_manager as fm
            preferred_fonts = [
                'Microsoft YaHei',
                'Segoe UI',
                'Arial Unicode MS',
                'Noto Sans CJK SC',
                'Noto Sans CJK JP',
                'Noto Sans',
                'WenQuanYi Micro Hei',
                'WenQuanYi Zen Hei',
                'SimHei',
                'STHeiti',
                'Heiti SC',
                'DejaVu Sans',
                'Arial'
            ]
            for font in preferred_fonts:
                try:
                    fpath = fm.findfont(font, fallback_to_default=False)
                    if fpath and os.path.exists(fpath):
                        ax.set_title(ax.get_title(), fontname=font)
                        ax.set_xlabel(ax.get_xlabel(), fontname=font)
                        ax.set_ylabel(ax.get_ylabel(), fontname=font)
                        break
                except Exception:
                    continue

            # 调整边距
            plt.tight_layout(rect=[0, 0, 1, 0.97])

            # 保存图片
            output_path = os.path.join(os.path.dirname(__file__), '..', 'data', 'recent_20_changes.png')
            plt.savefig(output_path, facecolor=fig.get_facecolor(), bbox_inches='tight')
            plt.close(fig)
            self.logger.info(f"最近20次电量变化曲线图已保存到: {output_path}")
        except Exception as e:
            self.logger.warning(f"生成最近20次电量变化曲线图PNG失败: {e}")
    
    def run(self):
        """运行监控流程"""
        try:
            self.logger.info("开始南京大学电费监控流程（自动无头模式）")

            # 初始化并清空本次 workflow 运行的验证码图片目录
            self.init_qr_pics_dir()
            
            # 1. 获取登录凭据
            self.get_user_credentials()
            
            # 2. 打开页面
            self.logger.info(f"正在打开页面: {self.url}")
            try:
                self.driver.get(self.url)
            except Exception as e:
                self.logger.error(
                    "无法打开南京大学电费页面，请检查当前网络能否直连 "
                    "epay.nju.edu.cn / authserver.nju.edu.cn"
                    "（使用境外 VPN/代理或境外 CI runner 时连接会被关闭）: "
                    f"{str(e).splitlines()[0]}"
                )
                return False
            time.sleep(3)

            # 检查是否落在 Chrome 网络错误页（如 ERR_CONNECTION_CLOSED）
            accessible, reason = self._check_page_accessible()
            if not accessible:
                self.logger.error(
                    f"无法访问南京大学统一认证页面：{reason}。"
                    "请确认运行环境可直连 epay.nju.edu.cn / authserver.nju.edu.cn；"
                    "境外 VPN/代理或境外 CI runner 会被拒绝连接（ERR_CONNECTION_CLOSED）"
                )
                return False
            # 测试模式：保存初始登录页快照
            self.save_page_snapshot("01_login_page_loaded")
            
            # 3. 等待登录表单加载
            if not self.wait_for_login_form():
                self.logger.error("登录表单加载失败")
                return False
            # 测试模式：登录表单加载完成
            self.save_page_snapshot("02_login_form_ready")
            
            # 4. 填写登录表单
            if not self.fill_login_form():
                self.logger.error("填写登录表单失败")
                return False
            # 测试模式：表单已填写
            self.save_page_snapshot("03_form_filled_initial")
            
            # 5. 处理验证码（内部负责在有/无验证码场景下点击登录按钮）
            if not self.handle_captcha():
                self.logger.error("验证码处理或登录过程失败")
                return False
            
            # 7. 等待登录成功
            if not self.wait_for_login_success():
                self.logger.error("登录失败")
                return False
            # 测试模式：已通过统一认证并进入电费页面
            self.save_page_snapshot("06_login_success_electric_page")
            
            # 8. 点击充值按钮
            if not self.click_recharge_button():
                self.logger.warning("点击充值按钮失败，尝试直接提取数据")
            
            # 9. 提取剩余电量
            remaining_electricity = self.extract_remaining_electricity()

            # 如果未能成功提取电量，视为本次流程失败（可能是验证码/登录异常导致未进入目标页面）
            if remaining_electricity is None:
                self.logger.error("提取剩余电量失败，认为本次监控流程未成功，将交由上层重试")
                return False

            # 10. 保存数据
            self.save_data(remaining_electricity)

            # 11. 根据电量阈值发送邮件提醒（如已配置）
            self.send_email_alert_if_needed(remaining_electricity)
            
            self.logger.info("监控流程完成")
            return True
            
        except Exception as e:
            self.logger.error(f"监控流程出错: {e}")
            return False
        
        finally:
            if self.driver:
                self.driver.quit()

def main():
    """主函数"""
    import sys
    
    # 在 workflow 环境中使用 config_workflow.json（由 workflow 可注入 secrets）
    config_file = "config_workflow.json"
    if len(sys.argv) > 1:
        config_file = sys.argv[1]
    
    monitor = NJUElectricMonitor(config_file)
    try:
        success = monitor.run()
        if not success:
            print("监控流程失败，未能成功获取电量数据")
            sys.exit(1)
    except KeyboardInterrupt:
        print("\n用户中断程序")
        sys.exit(1)
    except Exception as e:
        print(f"程序运行出错: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()