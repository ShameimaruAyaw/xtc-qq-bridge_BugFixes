# -*- coding: utf-8 -*-
"""登录相关：登录页表单输入、账号密码登录、登录页判定（原 xiaotiancai.py 的一部分，逻辑未改动）。"""
from __future__ import annotations

from .constants import *  # noqa: F401,F403


class LoginMixin:
    """登录相关：登录页表单输入、账号密码登录、登录页判定"""

    def _field_verifier(self, field_node=None):
        """生成 input_text 的校验回调工厂：必须**按行精确匹配**目标文本。

        为什么无需"输入框非空即成功"：登录页有多个 EditText，把手机号写进密码框、
        或残留上一次的内容时，非空判定会误报成功，导致后续逻辑"找不到控件"反复重输
        （用户遇到的密码被输好几遍）。这里要求某一行的文本恰好等于目标值；
        **密码框显示为掩码**（••••/圆点）时按"已清空且长度一致"判断，
        否则掩码文本永远不等于明文密码 -> 会被误判为没输进去而重复输入。
        """
        masked = self._is_masked_field(field_node)

        def _verify_text(expected: str):
            want = (expected or "").strip()

            def _v() -> bool:
                try:
                    root = self.adb.dump_ui(retries=1, delay=0.0)
                except AdbError:
                    return True  # 无法读取界面时不阻塞流程
                rows = self._input_row_texts(root)
                if not rows:
                    return True
                for r in rows:
                    cur = (r or "").strip()
                    if cur == want:
                        return True
                    if masked and cur and self._is_mask_text(cur) and len(cur) == len(want):
                        return True
                return False

            return _v

        return _verify_text

    @staticmethod
    def _is_masked_field(node) -> bool:
        if node is None:
            return False
        try:
            if (node.get("password", "") or "").lower() == "true":
                return True
            hint = (node.get("text", "") or "") + (node.get("content-desc", "") or "")
            return "密码" in hint
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _is_mask_text(text: str) -> bool:
        """掩码文本判定：全部由圆点/星号/实心点构成（允许尾部空格）。

        注意：下面这串字符是**功能字符**（App 可能用其中任意一种渲染密码掩码），
        不是装饰符号，清理"特殊符号"时不要删；它们都是 GBK 可编码的。
        """
        s = (text or "").strip()
        if not s:
            return False
        return all(ch in "•·*＊●○□■" for ch in s)

    def _input_row_texts(self, root: ET.Element) -> list[str]:
        """当前界面上所有输入类控件的文本（EditText 优先，其次聚焦节点）。"""
        rows: list[str] = []
        for n in root.iter("node"):
            cls = n.get("class", "") or ""
            if cls.endswith("EditText"):
                rows.append(n.get("text", "") or "")
        if rows:
            return rows
        for n in root.iter("node"):
            if (n.get("focusable", "") or "") == "true" and (n.get("text", "") or ""):
                rows.append(n.get("text", "") or "")
        return rows

    @staticmethod
    def _is_code_field(node) -> bool:
        """是不是**短信验证码**输入框（缺陷 B4）。

        短信登录页的「验证码」框和密码框一样都是 EditText，只看"是不是第二个输入框"
        就会把密码填进验证码框；必须按控件自身的语义识别：
        - resource-id 末段含 verify/vcode/captcha/code/sms 等字样；
        - hint/文案含「验证码 / 短信码 / 校验码 / 获取验证码」。

        放在密码判定**之前**：一个框只要明确写着"验证码"，就绝不能再被当成密码框。
        """
        try:
            rid = (node.get("resource-id", "") or "").split("/")[-1].lower()
            blob = ((node.get("text", "") or "")
                    + (node.get("content-desc", "") or "")
                    + (node.get("hint", "") or ""))
        except Exception:  # noqa: BLE001 个别假节点/异常属性不影响判定
            return False
        if any(w in rid for w in ("country", "area")):
            return False          # 区号/国家码选择框不是短信验证码
        if any(w in rid for w in ("verify", "vcode", "captcha", "smscode", "sms_code",
                                  "checkcode", "check_code")):
            return True
        # 「code」这个词很常见，只认末段以 code 结尾或 _code 片段（et_login_code 等）；
        # 不做任意子串匹配，避免把 encode/decode 之类的名字误判。
        if rid.endswith("code") or "code_" in rid or "_code" in rid:
            return True
        return any(w in blob for w in ("验证码", "短信码", "校验码", "获取验证码"))

    @staticmethod
    def _edit_field_role(node) -> str:
        """输入框的语义角色：`'password'` / `'account'` / `'code'` / `''`（认不出来）。

        登录页不同版本/机型上输入框的**顺序**并不可靠（有用例把验证码框排在最前、
        也有把密码框放在手机号上面的），所以必须按控件本身的语义定位：
        - 验证码框（resource-id/hint/文案命中验证码）-> `'code'`；
        - password="true"、resource-id 末段含 pwd/pass/password、文案含「密码」-> 密码框；
        - resource-id 末段含 phone/mobile/tel/account/user/email、文案含
          「手机号/账号/用户名/邮箱」-> 账号（手机号）框。
        先判验证码、再判密码：账号框的提示文案有时也带"账号密码登录"这类底栏文字之外
        的内容，密码特征更专一；而"验证码"框一旦被误判成密码框，密码就会填错地方。
        """
        if LoginMixin._is_code_field(node):
            return "code"
        rid = ""
        try:
            rid = (node.get("resource-id", "") or "").split("/")[-1].lower()
        except Exception:  # noqa: BLE001 个别假节点/异常属性不影响判定
            rid = ""
        blob = ((node.get("text", "") or "")
                + (node.get("content-desc", "") or "")
                + (node.get("hint", "") or ""))
        if ((node.get("password", "") or "").lower() == "true"
                or any(w in rid for w in ("password", "passwd", "pwd"))
                or "密码" in blob):
            return "password"
        if (any(w in rid for w in ("phone", "mobile", "tel", "account", "user", "email"))
                or any(w in blob for w in ("手机号", "手机", "账号", "账户", "用户名", "邮箱"))):
            return "account"
        return ""

    def _pick_login_edits(self, root: ET.Element, edits: list | None = None) -> tuple:
        """从登录页界面里挑出 (账号框, 密码框)；数量不足/无法定位时为 None。

        **为什么不能按 y 序取前两个**（缺陷 A4）：旧实现只要求"至少 2 个 EditText"
        就按 y 排序取前两个。一旦页面上多出一个输入框（验证码、搜索、版本差异留下的
        隐藏框），或两个框的上下顺序变化，密码就会被填进错误的框 —— 轻则登录失败，
        重则触发安全验证/风控。这里先按 resource-id / hint / 文案语义定位；
        语义定位不全时才退回"按 y 序取前两个"，并记 debug 日志说明发生了退化。

        **验证码框绝不能补成密码框**（缺陷 B4）：短信登录页是「手机号 + 验证码」，
        旧实现"只识别出一个角色、界面上正好两个输入框 -> 另一个补齐"会把验证码框
        当成密码框，密码于是被填进「验证码」。现在的规则：
        * 补齐只用于另一个框**确实无法识别语义**（role == ''）的通用输入框；
        * 页面上只要有明确的验证码框、又没同时找到账号+密码，就直接返回 (None, None)
          —— 不补齐、也不做 y 序兜底，让 `_is_account_login_page()` 判否并触发
          "点账号密码登录切页"。
        """
        if edits is None:
            edits = self.adb.find_elements(root, class_name="EditText")
        if len(edits) < 2:
            return None, None
        account = password = None
        has_code = False
        for n in edits:
            role = self._edit_field_role(n)
            if role == "code":
                has_code = True
            elif role == "password" and password is None:
                password = n
            elif role == "account" and account is None:
                account = n
        if account is not None and password is not None and account is not password:
            return account, password
        # 只识别出一个角色、且界面上正好两个输入框：另一个必须是**无法识别语义**的
        # 通用框才补齐（有验证码框时不补，见上）。
        if len(edits) == 2 and not has_code:
            other = None
            if account is not None:
                other = edits[0] if edits[1] is account else edits[1]
            elif password is not None:
                other = edits[0] if edits[1] is password else edits[1]
            if other is not None and self._edit_field_role(other) == "":
                if account is not None and password is None:
                    password = other
                elif password is not None and account is None:
                    account = other
            if account is not None and password is not None:
                self.log("debug", "登录页只按语义定位到一个输入框，另一个按剩余通用控件补齐")
                return account, password
        if has_code:
            # 有验证码框却没有同时定位到账号+密码 -> 这是短信登录页（或结构未知的
            # 混合页），宁可返回 None 让上层去切"账号密码登录"，也不能猜。
            self.log("debug", "登录页存在验证码输入框，未同时找到账号+密码，"
                              "不按账密页处理（避免把密码填进验证码框）")
            return None, None
        # 完全定位不到（或识别结果落在同一个节点）：退回按 y 序取前两个
        ordered = sorted(edits, key=lambda n: (self._bounds(n) or (0, 0, 0, 0))[1])
        self.log("debug",
                 f"登录页输入框无法按 id/提示文案定位（共 {len(edits)} 个），"
                 f"退回按 y 序取前两个（这是兜底路径，建议运行 tools/dump_ui.py 补充 ui 配置）")
        return ordered[0], ordered[1]

    def fill_login_form(self, edits: list, values: list) -> tuple[bool, list[str]]:
        """按行填入登录表单，返回 (是否全部成功, 最终各行文本)。

        每个字段：点击聚焦 -> 清空（必要时删两行，避免残留）-> 注入 -> 按行校验。
        校验失败只"清空重填一次"，绝不重复追加，因此不会出现"密码被输好几遍"。
        密码框显示为掩码时按长度校验（见 _field_verifier）。
        """
        final: list[str] = []
        for edit, value in zip(edits, values):
            if not value:
                continue
            ok_field = False
            for attempt in (1, 2):
                self.adb.tap_element(edit)
                time.sleep(1.2)
                self.adb.clear_text_field()   # 尽量清空前后文本（含掩码字段的残留）
                time.sleep(0.4)
                ok_field = self.adb.input_text(
                    value, verify=self._field_verifier(edit)(value), retries=2)
                time.sleep(0.4)
                final = self._input_row_texts(self._current_root())
                if self._field_looks_ok(edit, value, final):
                    ok_field = True
                    break
                self.log("warning",
                         f"第 {attempt} 次输入未确认（当前输入框内容={final!r}），清空后重试")
            if not ok_field:
                return False, final
        return True, final

    def _field_looks_ok(self, edit, value: str, rows: list[str]) -> bool:
        """最终判定：明文逐行精确匹配；掩码字段按"非空且长度等于目标长度"。"""
        want = (value or "").strip()
        if any((r or "").strip() == want for r in rows):
            return True
        if self._is_masked_field(edit):
            for r in rows:
                cur = (r or "").strip()
                if cur and self._is_mask_text(cur) and len(cur) == len(want):
                    return True
                if cur == want:
                    return True
        return False

    def _current_root(self) -> ET.Element:
        try:
            return self.adb.dump_ui(retries=1, delay=0.0)
        except AdbError:
            return ET.Element("hierarchy")

    def login(self, phone: str, password: str) -> str:
        """账密登录小天才（手机号 + 密码，非验证码）。

        返回状态：
        - 'already' 已经登录，无需操作
        - 'ok'      登录成功
        - 'risk'    触发安全验证，需要用户手动在模拟器操作
        - 'fail'    确认的账号/密码错误等（登录失败）
        - 'timeout' 等待超时/网络类临时问题（**不能当成"密码错误"**，稍后应重试）
        - 'error'   流程异常（未找到控件/未配置账密）

        重要：登录中的界面（"登录中/正在验证/请稍候"）**绝不判失败**——历史版本因为把
        泛化的"失败/错误"当成密码错误，导致"明明在登录中却提示登录失败"，随后还被
        当成"已处理"而不再重试。
        """
        if not phone or not password:
            self.log("error", "账密登录需要 config.yaml -> xiaotiancai.login.phone / password")
            return "error"
        # 只有明确重新读界面后仍显示未登录才会走登录流程（避免缓存/偶发 dump 失败误判）
        if self.is_logged_in(force=True):
            return "already"
        try:
            # 0) 确保 App 在前台 + 处理首启隐私弹窗/权限等（已在前台则完全不重启 App）
            self.launch()
            self._dismiss_blockers()
            # 1) 进入登录页（欢迎页 -> 点"注册/登录"）
            root = self._dump_fast()
            if not self._is_login_page(root):
                entry = self._first(
                    self.adb.find_element(root, text="注册/登录", text_contains=True),
                    self.adb.find_element(root, content_desc="注册/登录"))
                if entry is None:
                    entry = self._first(
                        self.adb.find_element(root, text="登录", text_contains=True),
                        self.adb.find_element(root, content_desc="登录"))
                if entry is not None:
                    self.log("debug", f"点登录入口 {entry.get('bounds')}")
                    self.adb.tap_element(entry)
                    time.sleep(self._delay)
                    root = self._dump_fast()
            # 2) 切到"账号密码登录"（短信登录页底部多段链接的最左段）
            if not self._is_account_login_page(root):
                switch = self._find_account_login_entry(root)
                if switch is not None:
                    self.log("debug", f"点账密入口 {switch.get('bounds')}")
                    self._tap_entry_left(switch)
                    time.sleep(self._delay)
                    root = self._dump_fast()
                else:
                    self.log("debug", "未找到账密入口（可能已在账密页）")
            # 3) 找手机号 + 密码两个输入框（确认确实在账密页，避免把密码写进短信页）。
            #    按 resource-id/hint/文案语义定位，而不是按 y 序数前两个（缺陷 A4）：
            #    页面上多一个输入框或顺序变化时，按 y 序会把密码填进错误的框。
            phone_edit, password_edit = self._pick_login_edits(root)
            if phone_edit is None or password_edit is None:
                self.log("error", "未找到账密输入框（页面结构变化？运行 python tools/dump_ui.py 查看登录页）")
                return "error"
            edit_count = len(self.adb.find_elements(root, class_name="EditText"))
            self.log("debug",
                     f"账密页就绪：前台={self.current_activity()} 输入框={edit_count}")
            # 4) 输入手机号、密码（点击聚焦 -> 清空 -> 注入 -> **按行精确校验**）
            ok_fill, final_rows = self.fill_login_form(
                [phone_edit, password_edit], [phone, password])
            if not ok_fill:
                self.log("error",
                         f"登录表单输入未确认：输入框内容={final_rows!r}"
                         "（运行 python tools/dump_ui.py 查看登录页控件）")
                return "error"
            # 5) 勾选协议：只有**明确未勾选**（checked=false）才点，
            #    属性缺失时不乱点（避免把已勾选的又取消，实机上会被"请勾选协议"拦住）
            root = self._dump_fast()
            cb = self._first(
                self.adb.find_element(root, class_name="CheckBox"),
                self.adb.find_element(root, resource_id="com.xtc.watch:id/cb_protocol"))
            if cb is not None and (cb.get("checked", "") or "").lower() == "false":
                self.log("debug", "勾选用户协议")
                self.adb.tap_element(cb)
                time.sleep(0.4)
            # 6) 点登录（先收起键盘——输入密码后键盘仍打开，会挡住/截获点击）
            #    未离开账密登录页说明点击被吞，重试最多 3 次；
            #    若被"请勾选协议"拦住，则补勾一次再点。
            #    **必须确认键盘真的可见**再按返回键：桥接用的是 ADBKeyBoard 这类无界面
            #    输入法（`ime_shown()` 常为 False），此时 BACK 不是收键盘而是"返回上一页"，
            #    会从账密登录页退回欢迎页甚至退出 App；随后找不到登录按钮 ->
            #    报出误导性的"未找到登录按钮（页面结构变化？）"，并一直登录不上。
            if (self.login_cfg.get("close_keyboard_before_tap", True)
                    and self.keyboard_visible()):
                self.adb.keyevent(4)
                time.sleep(0.5)
            tapped = False
            for attempt in range(1, 4):
                root = self._dump_fast()
                if self._needs_protocol_agree(root):
                    cb2 = self._first(
                        self.adb.find_element(root, class_name="CheckBox"),
                        self.adb.find_element(root, resource_id="com.xtc.watch:id/cb_protocol"))
                    if cb2 is not None:
                        self.log("info", "登录提示需要同意协议，补勾一次后重试")
                        self.adb.tap_element(cb2)
                        time.sleep(0.5)
                        root = self._dump_fast()
                btn = self._find_login_button(root)
                if btn is None:
                    break  # 页面已跳转（登录中/验证页/成功）
                self.log("debug", f"点登录按钮（第 {attempt} 次）{btn.get('bounds')}")
                self.adb.tap_element(btn)
                tapped = True
                time.sleep(1.5)
                act = self.current_activity()
                if "loginactivity" not in act.lower():
                    break  # 已离开账密登录页，请求已发出
                self.log("debug", "点击后仍在登录页，重试")
            if not tapped:
                self.log("error", "未找到登录按钮（页面结构变化？运行 dump_ui 查看）")
                return "error"
            return self._await_login_result()
        except AdbError as e:
            self.log("error", f"登录流程异常: {e}")
            return "error"

    def _await_login_result(self) -> str:
        """等待登录结果。**区分**"登录中"、"确证的失败"、"网络类临时问题"与"超时"。

        - 出现"登录中/正在验证/请稍候"等进度文案 -> 不判失败，继续等；
        - 明确账号/密码错误 -> 'fail'；
        - 网络类提示 -> 继续等到超时，返回 'timeout'（稍后重试，而不是当成密码错）；
        - 一直无法确证 -> 'timeout'。
        """
        try:
            wait = max(15.0, float(self.ui.get("login_timeout", 45) or 45))
        except (TypeError, ValueError):
            wait = 45.0
        hard_deadline = time.time() + wait + 30
        deadline = time.time() + wait
        progress_logged = False
        soft = ""
        while time.time() < deadline:
            time.sleep(1.5)
            try:
                if self.is_logged_in(force=True):
                    self.log("info", "小天才账密登录成功")
                    return "ok"
                root = self._dump_fast()
                risk = self._detect_risk(root)
                if risk:
                    self.log("warning", f"登录触发安全验证（{risk}），需要用户手动操作")
                    return "risk"
                if self._detect_login_progress(root):
                    if not progress_logged:
                        self.log("info", "登录进行中（界面提示登录中/验证中），继续等待结果")
                        progress_logged = True
                    deadline = min(hard_deadline, max(deadline, time.time() + 15))
                    continue
                soft = self._detect_soft_error(root) or soft
                err = self._detect_login_error(root)
                if err:
                    self.log("error", f"登录失败（明确错误）: {err}")
                    return "fail"
            except AdbError:
                continue
        if soft:
            self.log("warning", f"登录未在时限内完成（疑似临时问题：{soft}）——稍后会自动重试")
        else:
            self.log("warning", "登录结果超时未确定（界面既没有成功也没有明确错误）——稍后会自动重试")
        return "timeout"

    def _is_login_page(self, root: ET.Element) -> bool:
        """当前页面是否为登录页（短信/账密均可）。
        以输入框/获取验证码等登录页专属元素为准——欢迎页虽有"注册/登录"文案，但不是登录页。"""
        if self.adb.find_elements(root, class_name="EditText"):
            return True
        texts = "".join(n.get("text", "") for n in root.iter("node"))
        return "获取验证码" in texts or "短信验证码登录" in texts

    def _is_account_login_page(self, root: ET.Element) -> bool:
        """是否为账密登录页：能定位到「账号 + 密码」两个输入框。

        旧实现只数 `len(EditText) >= 2`（缺陷 A4）：登录页多一个输入框（验证码、
        搜索框等）就会被误认为账密页；改为与真正填表使用**同一套定位逻辑**
        （`_pick_login_edits`），判定与填表就不会各说各话。

        短信登录页（手机号 + 验证码）必须返回 False（缺陷 B4）：`_pick_login_edits`
        识别出验证码框后不会把它补成密码框、也不会走 y 序兜底，于是这里判否，
        上层才会去点「账号密码登录」切页，而不是把密码填进验证码框。
        """
        account, password = self._pick_login_edits(root)
        return account is not None and password is not None

    def _find_account_login_entry(self, root: ET.Element):
        """切到账密登录的入口（短信页底部文案 '账号密码登录' 等）。"""
        return self._first(
            self.adb.find_element(root, text="账号密码登录", text_contains=True),
            self.adb.find_element(root, content_desc="账号密码登录"))

    def _tap_entry_left(self, node) -> None:
        """多段链接（'账号密码登录｜注册｜忘记密码…'）点最左段；普通节点点中心。"""
        b = self._bounds(node)
        if b is None:
            self.adb.tap_element(node)
            return
        x1, y1, x2, y2 = b
        text = node.get("text", "")
        if "｜" in text or "|" in text:
            self.adb.tap(x1 + int((x2 - x1) * 0.2), (y1 + y2) // 2)
        else:
            self.adb.tap((x1 + x2) // 2, (y1 + y2) // 2)

    def _find_login_button(self, root: ET.Element):
        """登录按钮：精确文本"登录" -> id 末段是 login/btn_login 的控件 -> content-desc。

        实机（模拟器 + 小天才）实测：登录按钮是**无文本的可点击 RelativeLayout**
        （`rl_login_login`，clickable=true）。旧实现要求 class 含 "Text"/"Button"，
        于是"表单填好了却说未找到登录按钮"。现在只要 id 命中且**可点击**就认。
        （仍不能用"id 含 login"——tv_login_area_title / tv_login_bottom 等标签也含 login。）
        """
        n = self.adb.find_element(root, text="登录")
        if n is not None:
            return n
        for node in root.iter("node"):
            tail = self._id_tail(node).lower()
            if not (tail.endswith("login") or "login_btn" in tail or "btn_login" in tail):
                continue
            cls = node.get("class", "")
            if ("Text" in cls or "Button" in cls
                    or (node.get("clickable", "") or "") == "true"):
                return node
        return self._first(
            self.adb.find_element(root, content_desc="登录"),
            None)

    @staticmethod
    def _needs_protocol_agree(root: ET.Element) -> bool:
        """是否提示"需要勾选同意协议"（实机上未勾选时点登录会这样拦）。"""
        joined = "".join((n.get("text") or "") for n in root.iter("node"))
        return ("协议" in joined) and any(w in joined for w in ("请勾选", "请先", "未勾选", "勾选同意"))

    def _detect_risk(self, root: ET.Element) -> str:
        """检测安全验证（账号风险）界面，返回命中的标记文案；无则返回 ''。

        注意：不要用 "验证码" 这类宽泛词 —— 登录页底部固定有"短信验证码登录"、
        "获取验证码"等常驻文案，命中就误判。这条注意事项**必须由代码兜底**：
        `risk_markers` 是用户可配项，而随包模板曾把"验证码"写进默认值，于是用默认
        配置的用户每次自动登录都在第一轮被判成"触发安全验证"，按
        `login_retry_after_risk`（默认 900 秒）挂起等待人工，真正的密码错误反而看不见。
        """
        markers = self.ui.get("risk_markers",
                              ["安全验证", "风险", "滑块", "拖动滑块", "图形验证",
                               "完成验证", "请完成验证", "滑动验证"])
        texts = [n.get("text", "") for n in root.iter("node")]
        joined = "".join(texts)
        # 登录页常驻文案：命中标记若只是它的子串，就不算风险
        on_login_page = False
        try:
            on_login_page = bool(self._looks_like_login_page(root))
        except Exception:  # noqa: BLE001 判定失败时按"不是登录页"处理
            on_login_page = False
        for m in markers:
            if not m or m not in joined:
                continue
            if any(m in fp for fp in _RISK_FALSE_POSITIVES if fp in joined):
                continue        # 只出现在"短信验证码登录"这类常驻文案里
            if on_login_page and not any(w in joined for w in (
                    "请完成", "拖动", "滑块", "拼图", "验证后继续", "安全验证")):
                continue        # 仍在登录页且没有任何"要做验证"的动作提示
            return m
        return ""

    def _detect_login_progress(self, root: ET.Element) -> str:
        """检测"登录正在进行"的界面文案；命中返回文案，否则 ''。

        这类文案存在时**绝不能**判失败（用户报告的"登录中却提示登录失败"）。
        """
        markers = self.ui.get("login_progress_markers", list(_DEFAULT_LOGIN_PROGRESS))
        for n in root.iter("node"):
            blob = (n.get("text", "") or "") + (n.get("content-desc", "") or "")
            if not blob:
                continue
            for m in markers:
                if m and m in blob:
                    return m
        return ""

    def _detect_login_error(self, root: ET.Element) -> str:
        """检测**确证的**登录失败提示（账号/密码错误等）；不确定时返回 ''。

        规则（修复"登录中误报失败"）：
        1. 出现"登录中/正在验证/请稍候"等进度文案 -> 一律返回 ''（交给调用方继续等待）；
        2. 强标记（密码错误 / 账号不存在 / 次数过多 …）命中即返回；
        3. 配置里的弱标记（"失败"/"错误"/"不存在"这类泛化词）只有出现在**短文本节点**
           （toast/对话框文案，<=30 字）且**不含网络类词**时才采纳——
           这样"网络连接失败""加载失败，请重试"之类的临时问题不会被当成密码错误。
        """
        if self._detect_login_progress(root):
            return ""
        joined = "".join((n.get("text", "") or "") for n in root.iter("node"))
        joined += "".join((n.get("content-desc", "") or "") for n in root.iter("node"))
        for m in _STRONG_LOGIN_ERRORS:
            if m in joined:
                return m
        markers = self.ui.get("login_error_markers",
                              ["密码错误", "账号不存在", "手机号不存在", "错误", "失败", "次数过多"])
        for m in markers:
            if not m or m not in joined:
                continue
            if m in _STRONG_LOGIN_ERRORS:
                return m
            if self._weak_error_context(root, m):
                return m
        return ""

    def _weak_error_context(self, root: ET.Element, marker: str) -> bool:
        """泛化错误词（失败/错误/不存在）是否出现在可信的"短提示"节点里。"""
        for n in root.iter("node"):
            blob = ((n.get("text", "") or "") + (n.get("content-desc", "") or "")).strip()
            if not blob or marker not in blob or len(blob) > 30:
                continue
            if any(w in blob for w in _NET_WORDS) or any(w in blob for w in ("网络", "超时", "连接", "服务器")):
                continue  # 网络类 = 临时问题，不是密码错误
            cls = n.get("class", "") or ""
            if "Button" in cls or "EditText" in cls:
                continue  # 按钮/输入框上的文字不算错误提示
            return True
        return False

    def _detect_soft_error(self, root: ET.Element) -> str:
        """检测网络类/临时性提示（登录超时后用来说明原因，不作为失败依据）。"""
        for n in root.iter("node"):
            blob = ((n.get("text", "") or "") + (n.get("content-desc", "") or "")).strip()
            if not blob or len(blob) > 40:
                continue
            if any(w in blob for w in _NET_WORDS) or any(w in blob for w in ("网络", "超时", "服务器繁忙")):
                return blob
        return ""

