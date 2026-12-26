# -*- coding: utf-8 -*-
"""
@Time    : 2025/7/16 22:13
@Author  : QIN2DIM
@GitHub  : https://github.com/QIN2DIM
@Desc    : 增强版 Epic 登录流程（分步诊断 / 抗风控 / 防止未捕获超时崩溃）
"""
import asyncio
import json
import time
from contextlib import suppress

from hcaptcha_challenger.agent import AgentV
from loguru import logger
from playwright.async_api import expect, Page, Response

from settings import SCREENSHOTS_DIR, settings

URL_CLAIM = "https://store.epicgames.com/en-US/free-games"

CHALLENGE_TITLE_KEYWORDS = (
    "just a moment",
    "attention required",
    "access denied",
    "checking your browser",
    "verify you are human",
    "403 forbidden",
)


class EpicAuthorization:

    def __init__(self, page: Page):
        self.page = page

        self._is_login_success_signal = asyncio.Queue()
        self._is_refresh_csrf_signal = asyncio.Queue()
        self._cf_blocked = False
        self._last_login_error = None

    async def _on_response_anything(self, r: Response):
        # 先检测 Cloudflare 盾，不能只检查 POST
        with suppress(Exception):
            mitigated = r.headers.get("cf-mitigated", "")
            if r.status in (403, 429) and "challenge" in mitigated.lower():
                self._cf_blocked = True
                logger.warning(f"🛡️ 检测到 Cloudflare 挑战页: {r.status} {r.url}")

        if r.request.method != "POST" or "talon" in r.url:
            return

        with suppress(Exception):
            result = await r.json()
            result_json = json.dumps(result, indent=2, ensure_ascii=False)

            if "/id/api/login" in r.url and result.get("errorCode"):
                self._last_login_error = result
                logger.error(f"{r.request.method} {r.url} - {result_json}")
            elif "/id/api/analytics" in r.url and result.get("accountId"):
                self._is_login_success_signal.put_nowait(result)
            elif "/account/v2/refresh-csrf" in r.url and result.get("success", False) is True:
                self._is_refresh_csrf_signal.put_nowait(result)

    async def _diagnose(self, tag: str):
        """失败时输出当前页面真实状态，便于判断是选择器变更还是风控页"""
        with suppress(Exception):
            url = self.page.url
            title = await self.page.title()
            body = await self.page.locator("body").inner_text(timeout=3000)
            body = " ".join(body.split())[:500]
            cf = "YES" if (self._cf_blocked or await self._looks_like_challenge()) else "NO"
            logger.warning(
                f"[{tag}] CF={cf} | url={url} | title={title!r} | body={body!r}"
            )

    async def _looks_like_challenge(self) -> bool:
        with suppress(Exception):
            title = (await self.page.title()).lower()
            if any(k in title for k in CHALLENGE_TITLE_KEYWORDS):
                return True
            if await self.page.locator("text=Just a moment...").count():
                return True
        return False

    async def _click_any(self, selectors: list[str], timeout: int = 8000) -> bool:
        """按顺序尝试多个候选按钮选择器"""
        for selector in selectors:
            try:
                locator = self.page.locator(selector).first
                await locator.wait_for(state="visible", timeout=timeout)
                await locator.click(timeout=timeout)
                return True
            except Exception as err:
                logger.debug(f"候选按钮 {selector!r} 不可用: {err}")
        return False

    async def _handle_right_account_validation(self):
        """
        以下验证仅会在登录成功后出现
        """
        await self.page.goto("https://www.epicgames.com/account/personal", wait_until="networkidle")

        btn_ids = ["#link-success", "#login-reminder-prompt-setup-tfa-skip", "#yes"]

        # == 账号长期不登录需要做的额外验证 == #
        while self._is_refresh_csrf_signal.empty() and btn_ids:
            await self.page.wait_for_timeout(500)
            action_chains = btn_ids.copy()
            for action in action_chains:
                with suppress(Exception):
                    reminder_btn = self.page.locator(action)
                    await expect(reminder_btn).to_be_visible(timeout=1000)
                    await reminder_btn.click(timeout=1000)
                    btn_ids.remove(action)

    async def _login(self) -> bool | None:
        # 尽可能早地初始化机器人（挂载 hCaptcha 监听器）
        agent = AgentV(page=self.page, agent_config=settings)

        # {{< SIGN IN PAGE >}}
        logger.debug("Login with Email")

        try:
            point_url = "https://www.epicgames.com/account/personal?lang=en-US&productName=egs&sessionInvalidated=true"
            await self.page.goto(point_url, wait_until="domcontentloaded", timeout=60000)

            # 1. 使用电子邮件地址登录
            try:
                email_input = self.page.locator("#email")
                await email_input.wait_for(state="visible", timeout=15000)
            except Exception:
                await self._diagnose("login: 未找到 #email（可能被风控或登录页改版）")
                return None

            await email_input.clear()
            await email_input.type(settings.EPIC_EMAIL)

            # 2. 点击继续按钮
            if not await self._click_any(
                ["#continue", "//button[@aria-label='Continue']", "button:has-text('Continue')"]
            ):
                await self._diagnose("login: 未找到 #continue")
                return None

            # 3. 输入密码
            try:
                password_input = self.page.locator("#password")
                await password_input.wait_for(state="visible", timeout=15000)
            except Exception:
                await self._diagnose("login: 未找到 #password（可能停在人机验证/2FA/风控页）")
                return None

            await password_input.clear()
            await password_input.type(settings.EPIC_PASSWORD.get_secret_value())

            # 4. 点击登录按钮，触发人机挑战值守监听器
            if not await self._click_any(
                [
                    "#sign-in",
                    "//button[@data-testid='sign-in']",
                    "button[type='submit']",
                    "//button[contains(.,'Sign in') or contains(.,'Log In')]",
                ]
            ):
                await self._diagnose("login: 未找到 #sign-in（请查看截图确认页面状态）")
                return None

            # Active hCaptcha challenge
            await agent.wait_for_challenge()

            # Wait for the page to redirect
            await asyncio.wait_for(self._is_login_success_signal.get(), timeout=60)
            logger.success("Login success")

            await asyncio.wait_for(self._handle_right_account_validation(), timeout=60)
            logger.success("Right account validation success")
            return True
        except Exception as err:
            logger.warning(f"{err}")
            await self._diagnose("login: 异常")
            sr = SCREENSHOTS_DIR.joinpath("authorization")
            sr.mkdir(parents=True, exist_ok=True)
            with suppress(Exception):
                await self.page.screenshot(path=sr.joinpath(f"login-{int(time.time())}.png"))
            return None

    async def invoke(self):
        self.page.on("response", self._on_response_anything)

        for attempt in range(1, 4):
            self._cf_blocked = False
            self._last_login_error = None
            logger.debug(f"Authorization attempt {attempt}/3")

            await self.page.goto(URL_CLAIM, wait_until="domcontentloaded", timeout=60000)

            # 原版此处无 try/except，元素不存在会直接抛出 TimeoutError 终止整个任务
            try:
                is_logged_in = await self.page.locator("//egs-navigation").get_attribute(
                    "isloggedin", timeout=8000
                )
            except Exception:
                is_logged_in = None
                await self._diagnose("invoke: 未找到 //egs-navigation")
                if self._cf_blocked or await self._looks_like_challenge():
                    logger.warning("商店页被 Cloudflare 挑战接管，等待后重试")
                    await self.page.wait_for_timeout(3000)
                    continue

            if "true" == is_logged_in:
                logger.success("Epic Games is already logged in")
                return True

            if await self._login():
                return True

        logger.error(
            "Epic Games 授权失败（3 次尝试均未完成登录）；"
            "请检查 app/volumes/screenshots/authorization 下的截图与日志诊断信息"
        )
        return False
