# ============================================================
# K230 AI 词典笔 — dictionary_pen.py
# 摄像头 OCR 识别 → 有道翻译 API → LCD 屏幕显示原文+译文
# ============================================================
# 部署方式：将本文件拷贝到 SD 卡 /sdcard/ 目录下，
#           通过 CanMV IDE K230 运行即可。
# ============================================================

from libs.PipeLine import PipeLine
from libs.AIBase import AIBase
from libs.AI2D import Ai2d
from libs.Utils import *
import os, sys, ujson, gc, math, time
from media.media import *
import nncase_runtime as nn
import ulab.numpy as np
import image
import aicube
import _thread
import network
import socket
import hashlib
from machine import Pin, FPIOA

# ======================== 用户配置区 ========================

# WiFi 配置
WIFI_SSID = "ZTEAX3000MESH"            # ← 替换为您的 WiFi 名称
WIFI_PASSWORD = "Liuwei790526"     # ← 替换为您的 WiFi 密码

# 有道翻译 API 配置
YOUDAO_APP_KEY = "262d4977f034068e"
YOUDAO_APP_SECRET = "MbZZhAz8tewI0W5XLAmHBgiJQVFWy7LQ"

# 翻译方向配置（通过按键切换）
# 模式 0: 中文→英文   模式 1: 英文→中文
TRANSLATE_MODES = [
    {"from": "zh-CHS", "to": "en",     "label": "中→英"},
    {"from": "en",     "to": "zh-CHS", "label": "英→中"},
]

# 自定义按键 GPIO (庐山派 K230 = GPIO53, 按下为高电平)
BUTTON_GPIO = 53

# 显示模式: "lcd" 使用 ST7701 LCD, "hdmi" 使用 HDMI 输出
DISPLAY_MODE = "lcd"

# OCR 模型路径
OCR_DET_KMODEL = "/sdcard/examples/kmodel/ocr_det_int16.kmodel"
OCR_REC_KMODEL = "/sdcard/examples/kmodel/ocr_rec_int16.kmodel"
DICT_PATH = "/sdcard/examples/utils/dict.txt"

# OCR 参数（已恢复稳定配置）
RGB888P_SIZE = [640, 480]        # 降低分辨率以节省内存并提高帧率
OCR_DET_INPUT_SIZE = [640, 640]
OCR_REC_INPUT_SIZE = [512, 32]
MASK_THRESHOLD = 0.25            # 恢复适中阈值，过滤掉噪点
BOX_THRESHOLD = 0.3              # 恢复适中阈值，抑制乱飞的框

# 防抖参数（秒）：OCR 结果稳定多久后才触发翻译
DEBOUNCE_TIME = 1.5

# ======================== 界面配置 ========================
# 字体估算宽度比例 (高度的 0.6 倍)
FONT_ASPECT_RATIO = 0.6
# 模式：0=实景覆盖(AR), 1=分屏阅读(Dual View)
DISPLAY_STYLE = 0

# ======================== 按键模块 (主循环轮询) ========================
# ⚠️ 注意：K230 CanMV 固件当前不支持 Pin.irq() 中断模式
# 官方文档原文: "当前的CanMV固件还不支持将引脚配置为中断模式"
# 必须在主循环中用 poll_button() 轮询检测按键

# 全局变量：翻译模式 (0=中→英, 1=英→中)
translate_mode = 0
mode_changed_flag = False
# 用于长按检测
key_press_time = 0
style_changed_flag = False
# 上一帧的按键电平，用于检测边沿
_btn_last_val = 0

def init_button():
    """初始化自定义按键 GPIO53 为下拉输入"""
    fpioa = FPIOA()
    fpioa.set_function(BUTTON_GPIO, FPIOA.GPIO53)  # 映射为 GPIO53
    key = Pin(BUTTON_GPIO, Pin.IN, Pin.PULL_DOWN)  # 按下高电平，默认下拉低电平
    del fpioa
    print("[按键] GPIO{} 轮询模式初始化完成".format(BUTTON_GPIO))
    return key

def poll_button(key):
    """轮询检测短按(切语言)和长按(切排版)，由 button_thread 每 10ms 调用一次。
    
    逻辑：
      - 上升沿（0→1）：记录按下时刻
      - 下降沿（1→0）：计算持续时间
        * duration > 800ms → 长按，切换显示风格
        * 50ms < duration <= 800ms → 短按，切换翻译语言
    注意：此函数在子线程中运行，不能调用 print()（会导致并发崩溃）
    """
    global translate_mode, mode_changed_flag
    global key_press_time, style_changed_flag, DISPLAY_STYLE
    global _btn_last_val

    val = key.value()  # 读取当前电平
    t = time.ticks_ms()

    if val == 1 and _btn_last_val == 0:
        # 上升沿：按下，记录时刻
        key_press_time = t

    elif val == 0 and _btn_last_val == 1:
        # 下降沿：松开，判断时长
        if key_press_time > 0:
            duration = time.ticks_diff(t, key_press_time)
            if duration > 800:
                # 长按 > 800ms：切换显示风格
                DISPLAY_STYLE = 1 - DISPLAY_STYLE
                style_changed_flag = True
            elif duration > 50:
                # 短按 50~800ms：切换翻译方向
                translate_mode = 1 - translate_mode
                mode_changed_flag = True
            key_press_time = 0

    _btn_last_val = val

def button_thread(key):
    """独立按键轮询线程 — 每 10ms 扫描一次，不受 OCR 推理耗时影响。
    OCR 每帧约耗时 1~2 秒，若 poll_button 放在主循环则短按(100~400ms)必然被漏掉。
    """
    while True:
        poll_button(key)
        time.sleep_ms(10)

# ======================== WiFi 模块 ========================

def connect_wifi(ssid, password, timeout=10):
    """连接 WiFi，返回 IP 地址"""
    print("[WiFi] 正在连接:", ssid)
    sta = network.WLAN(0)
    sta.connect(ssid, password)
    start = time.time()
    while sta.ifconfig()[0] == '0.0.0.0':
        if time.time() - start > timeout:
            raise RuntimeError("[WiFi] 连接超时！请检查 SSID 和密码。")
        time.sleep(0.5)
    ip = sta.ifconfig()[0]
    print("[WiFi] 已连接，IP:", ip)
    return ip

# ======================== 有道翻译模块 ========================

def _truncate(q):
    """有道 API 的 input 截断规则"""
    if len(q) <= 20:
        return q
    return q[:10] + str(len(q)) + q[-10:]

def _generate_sign(app_key, app_secret, q, salt, curtime):
    """生成有道 API v3 签名: SHA256(appKey + input + salt + curtime + appSecret)"""
    input_str = _truncate(q)
    sign_str = app_key + input_str + salt + curtime + app_secret
    # K230 MicroPython 的 hashlib 不支持 hexdigest()，需手动转换
    raw = hashlib.sha256(sign_str.encode()).digest()
    sign = ''.join(['%02x' % b for b in raw])
    return sign

def _url_encode(text):
    """简易 URL 编码，处理中文和特殊字符"""
    result = ""
    for char in text:
        if char.isalpha() or char.isdigit() or char in "-_.~":
            result += char
        elif char == " ":
            result += "+"
        else:
            # 对非 ASCII 字符和特殊字符进行百分号编码
            encoded = char.encode("utf-8")
            for byte in encoded:
                result += "%%%02X" % byte
    return result

def translate_youdao(text, from_lang="auto", to_lang="en"):
    """调用有道翻译 API，返回翻译结果字符串"""
    if not text or text.strip() == "":
        return ""

    try:
        salt = str(time.ticks_ms())
        curtime = str(int(time.time()))
        sign = _generate_sign(YOUDAO_APP_KEY, YOUDAO_APP_SECRET, text, salt, curtime)
        print("[翻译] 签名生成完成, salt={}, curtime={}".format(salt, curtime))

        # 对 q 参数进行 URL 编码
        q_encoded = _url_encode(text)

        # 构造 POST 请求体 (application/x-www-form-urlencoded)
        params = "q={}&from={}&to={}&appKey={}&salt={}&sign={}&signType=v3&curtime={}".format(
            q_encoded, from_lang, to_lang, YOUDAO_APP_KEY, salt, sign, curtime
        )
        params_bytes = params.encode("utf-8")

        # DNS 解析
        host = "openapi.youdao.com"
        print("[翻译] DNS 解析中...")
        addr_info = socket.getaddrinfo(host, 443)
        if not addr_info:
            print("[翻译] DNS 解析失败")
            return "[DNS错误]"
        addr = addr_info[0][-1]
        print("[翻译] DNS 解析成功:", addr)

        # 建立 TCP 连接
        print("[翻译] 连接服务器...")
        s = socket.socket()
        s.connect(addr)

        # SSL 包装
        print("[翻译] SSL 握手中...")
        try:
            import ussl
            s = ussl.wrap_socket(s, server_hostname=host)
            print("[翻译] SSL 握手成功")
        except Exception as ssl_e:
            print("[翻译] SSL 失败:", ssl_e, "，尝试 HTTP...")
            try:
                s.close()
            except:
                pass
            # 回退到 HTTP 端口 80
            addr_info = socket.getaddrinfo(host, 80)
            addr = addr_info[0][-1]
            s = socket.socket()
            s.connect(addr)

        # 构造 HTTP 请求
        request = (
            "POST /api HTTP/1.0\r\n"
            "Host: {}\r\n"
            "Content-Type: application/x-www-form-urlencoded\r\n"
            "Content-Length: {}\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).format(host, len(params_bytes))

        # 发送请求头和请求体
        s.write(request.encode("utf-8"))
        s.write(params_bytes)
        print("[翻译] 请求已发送，等待响应...")

        # 读取响应
        response = b""
        while True:
            data = s.read(1024)
            if not data:
                break
            response += data
        s.close()

        print("[翻译] 收到响应，长度:", len(response))

        if len(response) == 0:
            print("[翻译] 空响应！")
            return "[空响应]"

        # 解析 JSON 响应
        body = response.split(b"\r\n\r\n", 1)
        if len(body) < 2:
            print("[翻译] 无法分离响应头和响应体")
            print("[翻译] 原始响应:", response[:200])
            return "[响应错误]"

        json_str = body[1]
        data = ujson.loads(json_str)
        error_code = data.get("errorCode", "unknown")
        if str(error_code) != "0":
            print("[翻译] API 错误码:", error_code)
            return "[错误:{}]".format(error_code)

        # 提取翻译结果
        translation = data.get("translation", [])
        if translation:
            result = translation[0]
            print("[翻译] \n  原文: {}\n  译文: {}".format(text, result))
            return result
        return "[无结果]"

    except Exception as e:
        print("[翻译] 异常:", e)
        return "[翻译失败]"

# ======================== 异步翻译引擎 ========================

# 全局翻译任务队列与并发锁
trans_queue = []
trans_lock = _thread.allocate_lock()
# 全局缓存：{原文: 译文}
trans_cache = {}
# 翻译线程运行状态
is_translating = False

def async_translator_thread():
    """后台独立翻译线程：不断从队列取词/句进行翻译，不阻塞主循环"""
    global is_translating, trans_queue, trans_cache, trans_lock
    print("[后台] 异步翻译线程已启动")
    while True:
        try:
            task = None
            trans_lock.acquire()
            if len(trans_queue) > 0:
                task = trans_queue.pop(0)
                is_translating = True
            else:
                is_translating = False
            trans_lock.release()

            if task:
                text = task["text"]
                from_lang = task["from"]
                to_lang = task["to"]
                
                # 只有不在缓存中才翻译
                if text not in trans_cache:
                    result = translate_youdao(text, from_lang, to_lang)
                    trans_lock.acquire()
                    trans_cache[text] = result
                    trans_lock.release()
                gc.collect()
            else:
                # 队列为空，休眠让出 CPU
                time.sleep(0.05)
        except Exception as e:
            # 防止线程因异常彻底死掉
            print("[后台] 线程异常:", e)
            try: trans_lock.release()
            except: pass
            time.sleep(1)

# ======================== 智能版面分析 ========================

def _cluster_text_lines(det_boxes, rec_texts):
    """
    智能版面聚合：将属于同一行的碎框拼合成完整的句子
    返回：[(融合后的边界框, 合并后的完整文本, 原始框索引列表), ...]
    """
    if not det_boxes or len(det_boxes) != len(rec_texts):
        return []

    lines = []
    for i in range(len(det_boxes)):
        pts = det_boxes[i]
        txt = rec_texts[i]
        if not txt:
            continue
        
        # 计算当前框的中心 Y 坐标和高度
        min_y = min(pts[1], pts[3], pts[5], pts[7])
        max_y = max(pts[1], pts[3], pts[5], pts[7])
        center_y = (min_y + max_y) / 2
        height = max_y - min_y
        
        # 计算中心 X 用于同行排序
        min_x = min(pts[0], pts[2], pts[4], pts[6])
        center_x = min_x
        
        # 寻找是否属于已有的行
        found_line = False
        for line in lines:
            l_center_y = line["center_y"]
            l_height = line["height"]
            
            # 如果中心 Y 坐标非常接近（差异 < 高度的一半），认为是同一行
            if abs(center_y - l_center_y) < (height + l_height) / 4:
                line["items"].append({"text": txt, "x": center_x, "idx": i})
                # 更新行的平均特征
                line["center_y"] = (line["center_y"] * len(line["items"]) + center_y) / (len(line["items"]) + 1)
                line["height"] = max(line["height"], height)
                found_line = True
                break
                
        if not found_line:
            lines.append({
                "center_y": center_y,
                "height": height,
                "items": [{"text": txt, "x": center_x, "idx": i}]
            })
            
    # 对每行内的碎片按 X 坐标排序，拼接文本
    clustered_results = []
    for line in lines:
        # 按从左到右排序
        line["items"].sort(key=lambda item: item["x"])
        
        merged_text = ""
        indices = []
        for item in line["items"]:
            # 如果末尾字符和开头字符都是 ASCII（如英文字母），则加空格
            # 这样避免了中文字符调用编码/isalpha引发的潜在异常
            if merged_text and item["text"] and ord(merged_text[-1]) < 128 and ord(item["text"][0]) < 128:
                merged_text += " " + item["text"]
            else:
                merged_text += item["text"]
            indices.append(item["idx"])
            
        clustered_results.append((merged_text, indices))
        
    return clustered_results

# ======================== OCR 模块 ========================

class OCRDetectionApp(AIBase):
    """OCR 文本区域检测"""
    def __init__(self, kmodel_path, model_input_size, mask_threshold=0.5,
                 box_threshold=0.2, rgb888p_size=[224, 224],
                 display_size=[1920, 1080], debug_mode=0):
        super().__init__(kmodel_path, model_input_size, rgb888p_size, debug_mode)
        self.kmodel_path = kmodel_path
        self.model_input_size = model_input_size
        self.mask_threshold = mask_threshold
        self.box_threshold = box_threshold
        self.rgb888p_size = [ALIGN_UP(rgb888p_size[0], 16), rgb888p_size[1]]
        self.display_size = [ALIGN_UP(display_size[0], 16), display_size[1]]
        self.debug_mode = debug_mode
        self.ai2d = Ai2d(debug_mode)
        self.ai2d.set_ai2d_dtype(nn.ai2d_format.NCHW_FMT, nn.ai2d_format.NCHW_FMT,
                                  np.uint8, np.uint8)

    def config_preprocess(self, input_image_size=None):
        with ScopedTiming("set preprocess config", self.debug_mode > 0):
            ai2d_input_size = input_image_size if input_image_size else self.rgb888p_size
            top, bottom, left, right, _ = letterbox_pad_param(self.rgb888p_size, self.model_input_size)
            self.ai2d.pad([0, 0, 0, 0, top, bottom, left, right], 0, [0, 0, 0])
            self.ai2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
            self.ai2d.build([1, 3, ai2d_input_size[1], ai2d_input_size[0]],
                           [1, 3, self.model_input_size[1], self.model_input_size[0]])

    def postprocess(self, results):
        with ScopedTiming("postprocess", self.debug_mode > 0):
            hwc_array = self.chw2hwc(self.cur_img)
            det_boxes = aicube.ocr_post_process(
                results[0][:, :, :, 0].reshape(-1),
                hwc_array.reshape(-1),
                self.model_input_size,
                self.rgb888p_size,
                self.mask_threshold,
                self.box_threshold
            )
            return det_boxes

    def chw2hwc(self, features):
        ori_shape = (features.shape[0], features.shape[1], features.shape[2])
        c_hw_ = features.reshape((ori_shape[0], ori_shape[1] * ori_shape[2]))
        hw_c_ = c_hw_.transpose()
        new_array = hw_c_.copy()
        hwc_array = new_array.reshape((ori_shape[1], ori_shape[2], ori_shape[0]))
        del c_hw_, hw_c_, new_array
        return hwc_array


class OCRRecognitionApp(AIBase):
    """OCR 文字识别"""
    def __init__(self, kmodel_path, model_input_size, dict_path,
                 rgb888p_size=[1920, 1080], display_size=[1920, 1080], debug_mode=0):
        super().__init__(kmodel_path, model_input_size, rgb888p_size, debug_mode)
        self.kmodel_path = kmodel_path
        self.model_input_size = model_input_size
        self.dict_path = dict_path
        self.rgb888p_size = [ALIGN_UP(rgb888p_size[0], 16), rgb888p_size[1]]
        self.display_size = [ALIGN_UP(display_size[0], 16), display_size[1]]
        self.debug_mode = debug_mode
        self.dict_word = None
        self.read_dict()
        self.ai2d = Ai2d(debug_mode)
        self.ai2d.set_ai2d_dtype(nn.ai2d_format.RGB_packed, nn.ai2d_format.NCHW_FMT,
                                  np.uint8, np.uint8)

    def config_preprocess(self, input_image_size=None, input_np=None):
        with ScopedTiming("set preprocess config", self.debug_mode > 0):
            ai2d_input_size = input_image_size if input_image_size else self.rgb888p_size
            top, bottom, left, right, _ = letterbox_pad_param(ai2d_input_size, self.model_input_size)
            self.ai2d.pad([0, 0, 0, 0, top, bottom, left, right], 0, [0, 0, 0])
            self.ai2d.resize(nn.interp_method.tf_bilinear, nn.interp_mode.half_pixel)
            self.ai2d.build([input_np.shape[0], input_np.shape[1], input_np.shape[2], input_np.shape[3]],
                           [1, 3, self.model_input_size[1], self.model_input_size[0]])

    def postprocess(self, results):
        with ScopedTiming("postprocess", self.debug_mode > 0):
            preds = np.argmax(results[0], axis=2).reshape((-1))
            output_txt = ""
            for i in range(len(preds)):
                if preds[i] != (len(self.dict_word) - 1) and \
                   (not (i > 0 and preds[i - 1] == preds[i])):
                    output_txt = output_txt + self.dict_word[preds[i]]
            return output_txt

    def read_dict(self):
        if self.dict_path != "":
            with open(self.dict_path, 'r') as file:
                line_one = file.read(100000)
                line_list = line_one.split("\r\n")
            self.dict_word = {num: char.replace("\r", "").replace("\n", "")
                              for num, char in enumerate(line_list)}


class OCRDetRec:
    """OCR 检测 + 识别 联合管线"""
    def __init__(self, ocr_det_kmodel, ocr_rec_kmodel, det_input_size, rec_input_size,
                 dict_path, mask_threshold=0.25, box_threshold=0.3,
                 rgb888p_size=[1920, 1080], display_size=[1920, 1080], debug_mode=0):
        self.rgb888p_size = [ALIGN_UP(rgb888p_size[0], 16), rgb888p_size[1]]
        self.display_size = [ALIGN_UP(display_size[0], 16), display_size[1]]
        self.ocr_det = OCRDetectionApp(
            ocr_det_kmodel, model_input_size=det_input_size,
            mask_threshold=mask_threshold, box_threshold=box_threshold,
            rgb888p_size=rgb888p_size, display_size=display_size, debug_mode=0
        )
        self.ocr_rec = OCRRecognitionApp(
            ocr_rec_kmodel, model_input_size=rec_input_size,
            dict_path=dict_path, rgb888p_size=rgb888p_size,
            display_size=display_size
        )
        self.ocr_det.config_preprocess()

    def run(self, input_np):
        """运行 OCR 检测+识别，返回 (框列表, 文字列表)"""
        det_res = self.ocr_det.run(input_np)
        boxes = []
        ocr_res = []
        for det in det_res:
            self.ocr_rec.config_preprocess(
                input_image_size=[det[0].shape[2], det[0].shape[1]],
                input_np=det[0]
            )
            ocr_str = self.ocr_rec.run(det[0])
            ocr_res.append(ocr_str)
            boxes.append(det[1])
            gc.collect()
        return boxes, ocr_res

    def deinit(self):
        self.ocr_det.deinit()
        self.ocr_rec.deinit()

def auto_wrap_text(text, font_size, max_width):
    """根据估算的字符像素宽度，将长文本自动切分为多行列表。
    汉字宽度约等于 font_size，英文大约等于 font_size * 0.6
    """
    lines = []
    current_line = ""
    current_w = 0
    
    for char in text:
        # 简单估算：ASCII 字符算 0.6 宽，其他（中文）算 1.0 宽
        char_w = font_size * 0.6 if ord(char) < 128 else font_size
        
        if current_w + char_w > max_width:
            lines.append(current_line)
            current_line = char
            current_w = char_w
        else:
            current_line += char
            current_w += char_w
            
    if current_line:
        lines.append(current_line)
    return lines

def draw_results(pl, display_size, rgb888p_size, det_boxes, rec_texts, clustered_lines, status_msg, mode_label="", display_style=0):
    """在 OSD 图层上绘制 OCR 检测框，并在原文位置覆盖显示翻译
       display_style: 0=实景覆盖(AR), 1=分屏阅读(Dual View)
    """
    global trans_lock, trans_cache
    pl.osd_img.clear()

    dw = display_size[0]
    dh = display_size[1]
    rw = rgb888p_size[0]
    rh = rgb888p_size[1]

    # 为了渲染方便，映射框索引到合并后的文本和翻译结果
    box_to_render_info = {}
    
    trans_lock.acquire()
    for merged_text, indices in clustered_lines:
        trans_text = trans_cache.get(merged_text, "")
        for i, original_idx in enumerate(indices):
            # 将多框聚合物的信息赋给第一个框作为主渲染框（带黑底），后续框只画框线
            if i == 0:
                box_to_render_info[original_idx] = {
                    "is_master": True,
                    "target_indices": indices, # 占据的总体范围
                    "merged_text": merged_text,
                    "trans_text": trans_text
                }
            else:
                box_to_render_info[original_idx] = {"is_master": False}
    trans_lock.release()

    # 1. 核心渲染区
    if display_style == 1:
        # ================= 分屏阅读模式 =================
        # 画一个大黑背景覆盖摄像头画面（预留底部状态栏空间）
        pl.osd_img.draw_rectangle(0, 0, dw, dh - 36, color=(0, 0, 0, 230), fill=True)
        # 顶部标题栏
        pl.osd_img.draw_string_advanced(10, 10, 24, "分屏阅读模式", color=(255, 200, 0))
        
        current_y = 50
        
        # 顺序打印缓存里面的句子（像读书一样排版）
        trans_lock.acquire()
        
        max_text_width = dw - 20  # 左右各预留 10 像素
        
        for merged_text, indices in clustered_lines:
            trans_text = trans_cache.get(merged_text, "")
            
            # --- 打印原文 (白色, 较小字体) 自动换行 ---
            orig_lines = auto_wrap_text(merged_text, 20, max_text_width)
            for line in orig_lines:
                pl.osd_img.draw_string_advanced(10, current_y, 20, line, color=(200, 200, 200))
                current_y += 26
                if current_y > dh - 60: break # 触底防溢出
            
            if current_y > dh - 60: break
            
            # --- 打印译文 (绿色, 较大字体) 自动换行 ---
            if trans_text:
                trans_lines = auto_wrap_text(trans_text, 28, max_text_width)
                for line in trans_lines:
                    pl.osd_img.draw_string_advanced(10, current_y, 28, line, color=(50, 255, 50))
                    current_y += 36
                    if current_y > dh - 60: break
            else:
                pl.osd_img.draw_string_advanced(10, current_y, 20, "翻译中...", color=(100, 100, 100))
                current_y += 28
                
            current_y += 12 # 段与段之间的额外行间距
            
            # 触底防溢出限制
            if current_y > dh - 60:
                break
        trans_lock.release()
        
    else:
        # ================= 实景覆盖模式 (AR) =================
        if det_boxes:
            for j in range(len(det_boxes)):
                pts = []
                for i in range(4):
                    px = int(det_boxes[j][(i * 2)] / rw * dw)
                    py = int(det_boxes[j][(i * 2 + 1)] / rh * dh)
                    pts.append((px, py))

                # 绘制检测框 (青色细线)
                for i in range(4):
                    x1, y1 = pts[i]
                    x2, y2 = pts[(i + 1) % 4]
                    pl.osd_img.draw_line((x1, y1, x2, y2), color=(255, 0, 200, 255), thickness=2)

                info = box_to_render_info.get(j)
                if info and info["is_master"]:
                    # 计算属于这个物理行的所有框的超级边界框(Super Box)
                    all_pts = []
                    for idx in info["target_indices"]:
                        for i in range(4):
                            all_pts.append((
                                int(det_boxes[idx][(i * 2)] / rw * dw),
                                int(det_boxes[idx][(i * 2 + 1)] / rh * dh)
                            ))
                    
                    min_x = min(p[0] for p in all_pts)
                    max_x = max(p[0] for p in all_pts)
                    min_y = min(p[1] for p in all_pts)
                    max_y = max(p[1] for p in all_pts)
                    box_w = max_x - min_x
                    box_h = max_y - min_y

                    merged_text = info["merged_text"]
                    trans_text = info["trans_text"]

                    if trans_text:
                        # 在超级框上画黑色半透明大背景
                        pad = 4
                        bg_x = max(0, min_x - pad)
                        bg_y = max(0, min_y - pad)
                        bg_w = min(box_w + pad * 2, dw - bg_x)
                        bg_h = min(box_h + pad * 2, dh - bg_y)
                        pl.osd_img.draw_rectangle(bg_x, bg_y, bg_w, bg_h, color=(0, 0, 0, 210), fill=True)

                        # 为了防止极长句子超出单行，若句子过长则缩小字体
                        font_size = max(16, min(32, box_h - 4))
                        
                        pl.osd_img.draw_string_advanced(
                            min_x, min_y + 2, font_size,
                            trans_text,
                            color=(50, 255, 50) # 更亮的绿色
                        )
                    else:
                        # 尚未翻译，在框上方小字显示识别的原文组合
                        font_size = max(14, min(24, box_h - 2))
                        pl.osd_img.draw_string_advanced(
                            min_x, max(0, min_y - font_size - 2), font_size,
                            merged_text,
                            color=(255, 255, 255)
                        )

    # 2. 底部状态栏 (窄条)
    bar_h = 36
    bar_y = dh - bar_h
    pl.osd_img.draw_rectangle(0, bar_y, dw, bar_h,
                               color=(0, 0, 0, 180), fill=True)
    pl.osd_img.draw_line((0, bar_y, dw, bar_y),
                          color=(0, 200, 255, 255), thickness=1)

    # 模式指示 (左侧, 黄色)
    if mode_label:
        pl.osd_img.draw_string_advanced(
            8, bar_y + 6, 22,
            mode_label,
            color=(255, 255, 0)
        )

    # 状态提示 (右侧, 灰色)
    if status_msg:
        pl.osd_img.draw_string_advanced(
            dw - 220, bar_y + 6, 22,
            status_msg,
            color=(180, 180, 180)
        )

# ======================== 主程序 ========================

def main():
    global translate_mode, mode_changed_flag
    global style_changed_flag, DISPLAY_STYLE
    global trans_queue, trans_cache, trans_lock, is_translating
    
    print("=" * 50)
    print("  K230 AI 词典笔 v2.0 (Async & Clustering)")
    print("  支持 智能版面聚合 + 异步发包 + 双屏阅读模式")
    print("=" * 50)

    # 0. 启动异步翻译线程
    _thread.start_new_thread(async_translator_thread, ())

    # 1. 初始化按键，启动独立轮询线程（每10ms扫描一次，不受OCR耗时影响）
    key_obj = init_button()
    _thread.start_new_thread(button_thread, (key_obj,))
    print("[按键] 独立轮询线程已启动")

    # 2. 连接 WiFi
    try:
        connect_wifi(WIFI_SSID, WIFI_PASSWORD)
    except RuntimeError as e:
        print(e)
        print("[提示] WiFi 连接失败，翻译功能将不可用，OCR 预览仍可运行。")

    # 3. 初始化 PipeLine (摄像头 + 显示)
    pl = PipeLine(rgb888p_size=RGB888P_SIZE, display_mode=DISPLAY_MODE)
    pl.create()
    display_size = pl.get_display_size()
    print("[显示] 分辨率:", display_size)

    # 4. 初始化 OCR 引擎
    ocr = OCRDetRec(
        OCR_DET_KMODEL, OCR_REC_KMODEL,
        det_input_size=OCR_DET_INPUT_SIZE,
        rec_input_size=OCR_REC_INPUT_SIZE,
        dict_path=DICT_PATH,
        mask_threshold=MASK_THRESHOLD,
        box_threshold=BOX_THRESHOLD,
        rgb888p_size=RGB888P_SIZE,
        display_size=display_size
    )
    print("[OCR] 初始化完成")

    # 5. 主循环状态变量
    # 逐行稳定性追踪器: {文本内容: 首次出现的ticks_ms}
    line_stability = {}
    status_msg = "就绪 - 请对准文字"

    print("[就绪] 将摄像头对准文字开始识别...")

    try:
        while True:
            with ScopedTiming("total", 1):
                img = pl.get_frame()

                # OCR 检测 + 识别
                det_boxes, rec_texts = ocr.run(img)
                
                # ==== 核心优化：智能版面聚合 ====
                clustered_lines = _cluster_text_lines(det_boxes, rec_texts)

                # 检查按键中断短按标志 (切语言)
                if mode_changed_flag:
                    mode_info = TRANSLATE_MODES[translate_mode]
                    status_msg = "语言已切换: " + mode_info["label"]
                    
                    trans_lock.acquire()
                    trans_cache = {}
                    while len(trans_queue) > 0:
                        trans_queue.pop()
                    trans_lock.release()
                    
                    print("[按键] 切换翻译模式:", mode_info["label"])
                    mode_changed_flag = False
                    line_stability = {}
                    
                # 检查按键中断长按标志 (切视图)
                if style_changed_flag:
                    style_name = "分屏阅读" if DISPLAY_STYLE == 1 else "实景覆盖"
                    status_msg = "已切至 " + style_name
                    print("[按键] 长按切换界面排版至:", style_name)
                    style_changed_flag = False

                # 当前翻译模式
                mode_info = TRANSLATE_MODES[translate_mode]

                # ======= 逐行独立防抖逻辑 =======
                # 核心思想：只要某一行的文字在连续帧中保持不变超过阈值，
                # 就立刻提交翻译，不管其他行是否仍在抖动。
                current_time = time.ticks_ms()
                
                # 本帧出现的所有合并文本集合
                current_texts = set()
                for merged_text, _ in clustered_lines:
                    if merged_text:
                        current_texts.add(merged_text)
                
                # 更新稳定性追踪器
                # 1) 新出现的文本：记录首次出现时间
                for txt in current_texts:
                    if txt not in line_stability:
                        line_stability[txt] = current_time
                
                # 2) 消失的文本：从追踪器中移除
                gone = []
                for txt in line_stability:
                    if txt not in current_texts:
                        gone.append(txt)
                for txt in gone:
                    del line_stability[txt]
                
                # 3) 检查哪些行已经稳定足够久 → 提交翻译
                debounce_ms = int(DEBOUNCE_TIME * 1000)
                newly_submitted = 0
                
                trans_lock.acquire()
                for txt in current_texts:
                    first_seen = line_stability.get(txt, current_time)
                    elapsed = current_time - first_seen
                    if elapsed >= debounce_ms:
                        # 这行文字已经稳定了！检查是否需要翻译
                        if txt not in trans_cache:
                            # 检查是否已经在队列中
                            in_queue = False
                            for t in trans_queue:
                                if t["text"] == txt:
                                    in_queue = True
                                    break
                            if not in_queue:
                                trans_queue.append({
                                    "text": txt,
                                    "from": mode_info["from"],
                                    "to": mode_info["to"]
                                })
                                newly_submitted += 1
                
                queue_len = len(trans_queue)
                has_cached = 0
                for txt in current_texts:
                    if txt in trans_cache:
                        has_cached += 1
                trans_lock.release()
                
                # 更新状态消息
                if not current_texts:
                    status_msg = "就绪 - 请对准文字"
                elif queue_len > 0 or is_translating:
                    status_msg = "云端翻译中 ({}句排队)...".format(queue_len)
                elif has_cached > 0:
                    status_msg = "翻译完成 ✓"
                else:
                    status_msg = "识别稳定中..."

                # 绘制结果（渲染聚合后的框和缓存文字）
                draw_results(
                    pl, display_size, RGB888P_SIZE,
                    det_boxes, rec_texts,
                    clustered_lines, status_msg,
                    mode_label=mode_info["label"],
                    display_style=DISPLAY_STYLE
                )

                pl.show_image()
                gc.collect()

    except KeyboardInterrupt:
        print("\n[退出] 用户手动停止")
    except Exception as e:
        print("[主循环] 异常:", e)
    finally:
        try:
            ocr.deinit()
        except:
            pass
        try:
            pl.destroy()
        except:
            pass
        print("[清理] 资源已释放")


if __name__ == "__main__":
    os.exitpoint(os.EXITPOINT_ENABLE)
    main()
