"""
天元归一
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
架构重设计（基于研究结论）：

  旧方案问题：文字→生图→图转3D
     Hunyuan3D训练数据是缩放到单位球内的小型独立物件
     建筑是复杂场景，单视角图片重建会导致背面塌陷/半个建筑/糊成一片

  新方案：文字→优化提示词→纯文字转3D（两步）
     文字转3D不存在单视角猜测背面问题，整体形体更完整

获取密钥：https://console.cloud.tencent.com/cam/capi
开通混元：https://console.cloud.tencent.com/hunyuan
开通生3D：https://console.cloud.tencent.com/ai3d
"""

bl_info = {
    "name":        "天元归一",
    "author":      "Tianyuan",
    "version":     (4, 0, 0),
    "blender":     (3, 0, 0),
    "location":    "View3D > Sidebar > 混元3D",
    "description": "中文描述→优化提示词→混元文字转3D，自动导入Blender",
    "category":    "Import-Export",
}

import bpy, os, json, time, hmac, hashlib, datetime
import tempfile, threading, traceback, zipfile
import urllib.request, urllib.error, ssl
from bpy.props import (StringProperty, EnumProperty,
                       PointerProperty, IntProperty)
from bpy.types import PropertyGroup, Operator, Panel


# ══════════════════════════════════════════════════════════════
# TC3-HMAC-SHA256 通用签名
# ══════════════════════════════════════════════════════════════

REGION = "ap-guangzhou"


def _sign(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _tc3_headers(secret_id, secret_key, host, service, version, action, body):
    ts   = int(time.time())
    date = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")
    ch = (
        "content-type:application/json\n"
        f"host:{host}\n"
        f"x-tc-action:{action.lower()}\n"
    )
    hp  = hashlib.sha256(body.encode()).hexdigest()
    cr  = "\n".join(["POST", "/", "", ch, "content-type;host;x-tc-action", hp])
    sc  = f"{date}/{service}/tc3_request"
    sts = "\n".join(["TC3-HMAC-SHA256", str(ts), sc,
                     hashlib.sha256(cr.encode()).hexdigest()])
    sk  = _sign(("TC3" + secret_key).encode(), date)
    sk  = _sign(sk, service)
    sk  = _sign(sk, "tc3_request")
    sig = hmac.new(sk, sts.encode(), hashlib.sha256).hexdigest()
    auth = (f"TC3-HMAC-SHA256 Credential={secret_id}/{sc}, "
            f"SignedHeaders=content-type;host;x-tc-action, Signature={sig}")
    return {
        "Authorization":  auth,
        "Content-Type":   "application/json",
        "Content-Length": str(len(body.encode("utf-8"))),
        "Host":           host,
        "X-TC-Action":    action,
        "X-TC-Version":   version,
        "X-TC-Timestamp": str(ts),
        "X-TC-Region":    REGION,
    }


def _call(sid, skey, host, service, version, action, params):
    body       = json.dumps(params, ensure_ascii=False)
    body_bytes = body.encode("utf-8")
    hdrs  = _tc3_headers(sid, skey, host, service, version, action, body)
    req   = urllib.request.Request(
        f"https://{host}/", data=body_bytes, headers=hdrs, method="POST")
    ctx   = ssl._create_unverified_context()
    last_err = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
                resp = json.loads(r.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            raise RuntimeError(f"HTTP {e.code}: {raw[:500]}")
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(2)
    else:
        raise RuntimeError(f"连接失败（重试3次）: {last_err}")
    inner = resp.get("Response", resp)
    err   = inner.get("Error")
    if err:
        code, msg = err.get("Code", ""), err.get("Message", "")
        if "ServiceNotActivated" in code or "NotActivated" in code:
            raise RuntimeError(
                f"服务未开通 [{code}]\n"
                "请依次开通：\n"
                "  混元大模型：https://console.cloud.tencent.com/hunyuan\n"
                "  混元生3D：  https://console.cloud.tencent.com/ai3d"
            )
        raise RuntimeError(f"[{code}] {msg}")
    return inner


def _download(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=120, context=ssl._create_unverified_context()) as r:
        with open(dest, "wb") as f:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                f.write(chunk)


def _download_with_progress(url, dest, on_progress):
    """带进度的下载函数"""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    ctx = ssl._create_unverified_context()

    # 先获取文件大小
    total_size = 0
    try:
        with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
            total_size = r.length
    except:
        pass

    downloaded = 0
    with urllib.request.urlopen(req, timeout=120, context=ctx) as r:
        with open(dest, "wb") as f:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)

                if on_progress and total_size > 0:
                    percent = 92 + int((downloaded / total_size) * 8)  # 下载阶段从92%到100%
                    size_str = f"{downloaded/1024/1024:.1f}MB / {total_size/1024/1024:.1f}MB"
                    on_progress(f"下载中… {percent}%", min(percent, 100), "downloading", 0, "", size_str)


def _unzip_model(zip_path):
    d = zip_path.replace(".zip", "_ext")
    os.makedirs(d, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as z:
        z.extractall(d)
    for ext in (".glb", ".obj", ".fbx", ".gltf"):
        for root, _, files in os.walk(d):
            for name in files:
                if name.lower().endswith(ext):
                    return os.path.join(root, name), ext
    raise RuntimeError("ZIP内未找到3D文件：" + str(os.listdir(d)))


# ══════════════════════════════════════════════════════════════
# Step 1  提示词优化（混元文本）
# ══════════════════════════════════════════════════════════════

HY_TEXT_HOST    = "hunyuan.tencentcloudapi.com"
HY_TEXT_SERVICE = "hunyuan"
HY_TEXT_VERSION = "2023-09-01"

EXPAND_SYSTEM = """你的任务：将用户的中文古建筑描述，转换为适配AI文字转3D模型的标准化英文提示词，确保生成的3D模型形体完整、逻辑正确、拓扑规范。

## 核心目标
生成一个完整、闭合、可直接使用的3D建筑模型，避免单视角重建导致的背面塌陷、缺失面、半个建筑等问题。

## ========================================
## 第一步：特征解析（必须执行）
## ========================================
从用户输入中解析以下五大类特征，仅提取明确提到的内容：

### 1. 朝代/风格（必须保留）
唐代 → Tang dynasty
宋代 → Song dynasty
元代 → Yuan dynasty
明代 → Ming dynasty
清代 → Qing dynasty
现代 → modern
不明确 → skip this

### 2. 建筑类型
宫殿 → palace
寺庙/佛寺 → temple
道观 → Taoist temple
亭台/凉亭 → pavilion
楼阁 → tower building
塔 → pagoda
城楼 → gate tower
四合院/民居 → courtyard house
牌坊 → memorial gateway

### 3. 屋顶形式（关键！必须精确映射）
庑殿顶/四面坡 → four-slope hip roof (最高等级)
歇山顶 → gable-hip roof
悬山顶 → overhanging gable roof
硬山顶 → flush gable roof
攒尖顶/锥顶 → pyramidal roof
卷棚顶 → curved roof
重檐 → double-eaved (两层屋檐)
单檐 → single-eaved (一层屋檐)

### 4. 结构与构件
朱红漆柱 → vermilion painted columns
红柱 → red columns
木柱 → timber columns
石柱 → stone columns
台基/石台基 → stone platform base
基座 → foundation base
飞檐/翘角 → upturned eaves
斗拱 → dougong brackets
楹联/门窗 → doors and windows
廊柱 → colonnade

### 5. 材质与色彩
黄琉璃瓦 → yellow glazed roof tiles
绿琉璃瓦 → green glazed roof tiles
灰瓦 → grey roof tiles
青砖 → grey brick
白石/汉白玉 → white marble
木材 → timber
清水混凝土 → fair-faced concrete
玻璃 → glass

## ========================================
## 第二步：逻辑一致性检查（必须执行）
## ========================================
检查以下矛盾，如有矛盾则优先保留第一个提到的特征：

1. 屋顶矛盾检测：
   - "庑殿"和"歇山"只能选一个（庑殿等级更高）
   - "平屋顶"和"坡屋顶"只能选一个
   - "重檐"可与任何坡屋顶组合

2. 时代特征冲突：
   - 唐代少用琉璃瓦（多用灰瓦）
   - 明清多用琉璃瓦
   - 斗拱唐代雄大，清代简化

3. 材质冲突：
   - "木构"和"混凝土"不能共存
   - "玻璃幕墙"通常是现代建筑

## ========================================
## 第三步：完整性保证（必须执行）
## ========================================
确保输出包含以下所有必要元素：

1. **形体完整性关键词**（必须全部包含）：
   - single complete object（单一完整对象）
   - closed topology（闭合拓扑）
   - watertight mesh（防水网格）
   - full structure（完整结构）
   - no background（无背景）

2. **Blender兼容性**（必须包含）：
   - blender compatible
   - centered model

3. **几何质量**（必须包含）：
   - clean geometry
   - proper proportions

## ========================================
## 第四步：输出格式（严格遵循）
## ========================================
输出结构：[时代风格] + [建筑类型] + [屋顶形式] + [结构构件] + [材质色彩] + [完整性关键词]

## 输出规则
- 严格只使用用户明确提到的内容
- 禁止添加任何用户未提及的特征
- 禁止添加额外装饰元素
- 总长度：30-80个单词
- 仅输出英文提示词，无任何解释

## 完整示例
输入：唐代佛寺正殿，重檐庑殿顶，朱红木柱，汉白玉石台基
输出：Tang dynasty Buddhist temple hall, double-eaved four-slope hip roof, upturned eaves, vermilion timber columns, white marble stone platform, 3D model, single complete object, closed topology, watertight mesh, full structure, no background, blender compatible, clean geometry, centered model

输入：明清皇家宫殿，重檐歇山顶，黄琉璃瓦，红柱，三层白石台基
输出：Ming-Qing royal palace, double-eaved gable-hip roof, yellow glazed roof tiles, red columns, three-tier white marble platform, 3D model, single complete object, closed topology, watertight mesh, full structure, no background, blender compatible, clean geometry, centered model

输入：六角凉亭，宋代，攒尖顶，灰瓦，红柱，石台基
输出：Song dynasty hexagonal pavilion, pyramidal roof, grey roof tiles, red columns, stone platform base, 3D model, single complete object, closed topology, watertight mesh, full structure, no background, blender compatible, clean geometry, centered model
"""


def step1_optimize_prompt(sid, skey, user_input, on_progress=None):
    if on_progress:
        on_progress("Step 1/2  优化3D提示词…", 5, "optimizing")
    resp = _call(sid, skey, HY_TEXT_HOST, HY_TEXT_SERVICE, HY_TEXT_VERSION,
                 "ChatCompletions",
                 {"Model":    "hunyuan-pro",
                  "Messages": [{"Role": "system", "Content": EXPAND_SYSTEM},
                                {"Role": "user",   "Content": user_input}],
                  "Stream":   False})
    try:
        prompt = resp["Choices"][0]["Message"]["Content"].strip()
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("混元文本返回格式异常：" + str(resp)[:300])
    if len(prompt) > 300:
        prompt = prompt[:300].rsplit(" ", 1)[0]
    if on_progress:
        on_progress(f"提示词优化完成", 10, "optimizing")
    return prompt


# ══════════════════════════════════════════════════════════════
# Step 2  混元生3D（纯文字）
# ══════════════════════════════════════════════════════════════

HY_3D_HOST    = "ai3d.tencentcloudapi.com"
HY_3D_SERVICE = "ai3d"
HY_3D_VERSION = "2025-05-13"

MODE_ACTIONS = {
    "rapid": ("SubmitHunyuanTo3DRapidJob", "QueryHunyuanTo3DRapidJob"),
    "pro":   ("SubmitHunyuanTo3DProJob",   "QueryHunyuanTo3DProJob"),
}


def step2_text_to_3d(sid, skey, prompt, mode, on_progress=None):
    submit_a, query_a = MODE_ACTIONS[mode]
    if on_progress:
        on_progress(f"Step 2/2  混元生3D ({mode})，提交任务…", 15, "submitting")

    _st["start_time"] = time.time()

    resp   = _call(sid, skey, HY_3D_HOST, HY_3D_SERVICE, HY_3D_VERSION,
                   submit_a, {"Prompt": prompt})
    job_id = resp.get("JobId", "")
    if not job_id:
        raise RuntimeError("未获得 JobId：" + str(resp)[:300])
    if on_progress:
        on_progress(f"任务已提交，排队中…", 20, "queueing", 1)

    # 轮询等待生成完成
    for i in range(180):
        time.sleep(5)
        r      = _call(sid, skey, HY_3D_HOST, HY_3D_SERVICE, HY_3D_VERSION,
                       query_a, {"JobId": job_id})
        status = (r.get("Status") or "").lower()
        prog   = r.get("Progress", "")
        queue_pos = r.get("QueuePosition", r.get("QueuePosition", 0))

        # 计算进度百分比 (假设总时间约8分钟=480秒, 5秒/次)
        # 开始生成后从20%到90%
        if status in ("processing", "generating", "running"):
            progress = min(20 + int((i * 5 / 480) * 70), 90)
        elif status in ("queueing", "queued", "pending"):
            progress = min(20, 10 + queue_pos * 2)
        else:
            progress = 20

        if on_progress:
            # 计算已用时间
            elapsed = int(time.time() - _st.get("start_time", time.time()))
            elapsed_str = f"{elapsed//60:02d}:{elapsed%60:02d}"
            on_progress(f"生成中… {prog}  [{status}]", progress, "generating", queue_pos, elapsed_str)

        if status in ("finish", "success", "succeed", "completed", "done"):
            url = ""
            file_size = 0
            for key in ("ResultFile3Ds", "Files", "ModelFiles"):
                files = r.get(key) or []
                if files:
                    url = files[0].get("Url", "")
                    file_size = files[0].get("Size", 0)
                    if url:
                        break
            if not url:
                url = r.get("ModelUrl") or r.get("GlbUrl") or ""
            if not url:
                raise RuntimeError(
                    "3D完成但无下载链接，响应：\n" +
                    json.dumps(r, ensure_ascii=False, indent=2)[:600])

            # 下载阶段
            if on_progress:
                size_str = f"{file_size/1024/1024:.1f}MB" if file_size else ""
                on_progress("生成完成！下载中…", 92, "downloading", 0, "", size_str)

            raw_path = url.split("?")[0].lower()
            ext = ".zip"
            for e in (".glb", ".obj", ".fbx", ".zip"):
                if raw_path.endswith(e):
                    ext = e
                    break
            dest = os.path.join(tempfile.gettempdir(),
                                f"hunyuan3d_{job_id[:8]}{ext}")

            # 带进度的下载
            _download_with_progress(url, dest, on_progress)

            if ext == ".zip":
                dest, ext = _unzip_model(dest)
            return dest, ext
        if status in ("failed", "fail", "error"):
            raise RuntimeError("生成失败：" + (r.get("ErrMsg") or str(r)[:200]))
    raise TimeoutError(f"等待超时（15分钟），任务ID：{job_id}")


# ══════════════════════════════════════════════════════════════
# 全局状态
# ══════════════════════════════════════════════════════════════

_st = {
    "status": "idle",
    "step": 0,
    "msg": "就绪",
    "prompt_opt": "",
    "model_path": "",
    "model_ext": "",
    "tb": "",
    # 扩展进度状态
    "progress_percent": 0,
    "progress_stage": "idle",
    "queue_position": 0,
    "start_time": 0,
    "download_size": "",
}


# ══════════════════════════════════════════════════════════════
# Properties
# ══════════════════════════════════════════════════════════════

# 分类预设
PRESETS_TANG = [
    ("唐代佛寺正殿，重檐庑殿顶，朱红木柱，石台基",             "唐式佛寺(庑殿)"),
    ("唐代佛塔，五层木结构，层层收分，灰瓦",                   "唐式木塔"),
    ("唐代宫殿建筑，重檐歇山顶，白石台基",                     "唐式宫殿"),
]

PRESETS_SONG = [
    ("宋代佛寺大殿，单檐歇山顶，斗拱精细，青砖墙",             "宋式佛寺"),
    ("宋代六角凉亭，攒尖顶，灰瓦，红柱，石台基",               "宋式六角亭"),
    ("宋代楼阁建筑，多层歇山顶，琉璃瓦",                       "宋式楼阁"),
]

PRESETS_MINGQING = [
    ("明清皇家宫殿，重檐庑殿顶，黄琉璃瓦，三层白石台基",       "皇家宫殿(庑殿)"),
    ("明清皇家宫殿，重檐歇山顶，黄琉璃瓦，红柱",               "皇家宫殿(歇山)"),
    ("清代四合院正房，硬山灰瓦顶，青砖墙，五开间",             "四合院正房"),
    ("清代牌坊，四柱三间，石柱石瓦",                           "石牌坊"),
]

PRESETS_PAGODA = [
    ("辽代五层木塔，逐层收分，每层有屋檐，砖石塔身",           "五层木塔"),
    ("宋代八角七层砖塔，密檐式，各层出檐",                     "七层砖塔"),
    ("明代六角五层石塔，攒尖顶，白石",                         "五层石塔"),
]

PRESETS_PAVILION = [
    ("宋代六角凉亭，攒尖顶，翘角飞檐，灰瓦，红柱",             "六角凉亭"),
    ("明代八角重檐亭，双层屋檐，黄瓦，红柱",                   "八角重檐亭"),
    ("清代圆形单檐亭，卷棚顶，灰瓦，绿柱",                     "圆形凉亭"),
]

PRESETS_GATE = [
    ("明代城楼，砖砌拱形城门洞，上建歇山顶木楼，灰瓦",         "城门楼"),
    ("清代城楼，三层重檐，砖石结构，黄瓦",                     "三层城楼"),
    ("村口石牌坊，四柱三间，飞檐翘角",                         "村口牌坊"),
]

# 合并所有预设
PRESETS = (PRESETS_TANG + PRESETS_SONG + PRESETS_MINGQING +
           PRESETS_PAGODA + PRESETS_PAVILION + PRESETS_GATE)

MODE_ITEMS = [
    ("pro",   "专业版（推荐，约8分钟）", "质量高，形体完整"),
    ("rapid", "极速版（约2分钟）",       "速度快，适合预览"),
]


# 进度阶段枚举
PROGRESS_STAGES = [
    ("idle", "就绪", "等待用户输入"),
    ("optimizing", "优化提示词", "正在分析描述"),
    ("submitting", "提交任务", "正在提交到服务器"),
    ("queueing", "排队等待", "等待生成队列"),
    ("generating", "生成中", "AI正在生成模型"),
    ("downloading", "下载模型", "正在下载结果"),
    ("importing", "导入Blender", "正在导入场景"),
    ("completed", "完成", "生成成功"),
    ("failed", "失败", "生成失败"),
]

# 朝代分类
DYNASTY_ITEMS = [
    ("不限", "不限", "不指定朝代"),
    ("唐", "唐代", "唐朝建筑"),
    ("宋", "宋代", "宋朝建筑"),
    ("元", "元代", "元朝建筑"),
    ("明", "明代", "明朝建筑"),
    ("清", "清代", "清朝建筑"),
]

# 建筑类型
BUILDING_TYPE_ITEMS = [
    ("宫殿", "宫殿", "宫殿建筑"),
    ("庙宇", "庙宇", "寺庙道观"),
    ("亭台", "亭台", "亭台楼阁"),
    ("塔楼", "塔楼", "古塔建筑"),
    ("城关", "城关", "城门城楼"),
    ("民居", "民居", "民居院落"),
]

# 屋顶形式
ROOF_TYPE_ITEMS = [
    ("庑殿顶", "庑殿顶", "四面坡屋顶"),
    ("歇山顶", "歇山顶", "歇山式屋顶"),
    ("悬山顶", "悬山顶", "悬山式屋顶"),
    ("硬山顶", "硬山顶", "硬山式屋顶"),
    ("攒尖顶", "攒尖顶", "锥形圆顶"),
    ("卷棚顶", "卷棚顶", "卷棚式屋顶"),
]

# 材质色彩
MATERIAL_ITEMS = [
    ("黄琉璃瓦", "黄琉璃瓦", "黄色琉璃瓦屋面"),
    ("灰瓦", "灰瓦", "普通灰瓦屋面"),
    ("青砖墙", "青砖墙", "青砖墙体"),
    ("白石", "白石", "白色石材"),
    ("朱红", "朱红", "朱红漆面"),
    ("木构", "木构", "木质结构"),
]


class TianyuanProps(PropertyGroup):
    secret_id:  StringProperty(name="SecretId",  subtype='PASSWORD', default="")
    secret_key: StringProperty(name="SecretKey", subtype='PASSWORD', default="")
    user_input: StringProperty(
        name="描述",
        default="唐代佛寺正殿，重檐庑殿顶，朱红木柱，石台基")
    mode_3d:    EnumProperty(name="生成精度", items=MODE_ITEMS, default="pro")

    # 新增：进度可视化属性
    status_msg:      StringProperty(default="就绪")
    step_num:        IntProperty(default=0)
    prompt_opt:      StringProperty(default="")
    progress_percent: IntProperty(name="进度", default=0, min=0, max=100)
    progress_stage:   EnumProperty(name="阶段", items=PROGRESS_STAGES, default="idle")
    queue_position:   IntProperty(name="队列", default=0)
    elapsed_time:     StringProperty(default="00:00")
    download_size:   StringProperty(default="")

    # 新增：用户引导属性
    dynasty:         EnumProperty(name="朝代", items=DYNASTY_ITEMS, default="唐")
    building_type:   EnumProperty(name="类型", items=BUILDING_TYPE_ITEMS, default="庙宇")
    roof_type:       EnumProperty(name="屋顶", items=ROOF_TYPE_ITEMS, default="庑殿顶")
    material:        EnumProperty(name="材质", items=MATERIAL_ITEMS, default="黄琉璃瓦")
    use_guide:       IntProperty(name="使用引导", default=0)  # 0=关闭, 1=开启


# ══════════════════════════════════════════════════════════════
# Operators
# ══════════════════════════════════════════════════════════════

class Tianyuan_OT_Run(Operator):
    bl_idname  = "tianyuan.run"
    bl_label   = "生成3D模型"
    bl_options = {'REGISTER', 'UNDO'}
    _timer     = None

    def execute(self, context):
        p = context.scene.tianyuan_props
        if not p.secret_id.strip() or not p.secret_key.strip():
            self.report({'ERROR'}, "请填写 SecretId 和 SecretKey")
            return {'CANCELLED'}
        if not p.user_input.strip():
            self.report({'ERROR'}, "请填写建筑描述")
            return {'CANCELLED'}

        # 重置进度状态
        _st.update({
            "status": "running",
            "step": 1,
            "msg": "启动…",
            "prompt_opt": "",
            "model_path": "",
            "model_ext": "",
            "tb": "",
            "progress_percent": 0,
            "progress_stage": "optimizing",
            "queue_position": 0,
            "start_time": time.time(),
            "download_size": "",
        })

        p.status_msg = "启动中…"
        p.step_num   = 1
        p.prompt_opt = ""
        p.progress_percent = 0
        p.progress_stage = "optimizing"
        p.queue_position = 0
        p.elapsed_time = "00:00"

        sid, skey = p.secret_id.strip(), p.secret_key.strip()
        inp, mode = p.user_input.strip(), p.mode_3d

        def run():
            try:
                _st["step"] = 1

                # Step 1: 优化提示词
                def progress_callback(msg, percent=0, stage="optimizing", queue=0, elapsed="", size=""):
                    _st.update({
                        "msg": msg,
                        "progress_percent": percent,
                        "progress_stage": stage,
                        "queue_position": queue,
                        "elapsed_time": elapsed,
                        "download_size": size,
                    })

                prompt = step1_optimize_prompt(
                    sid, skey, inp,
                    on_progress=progress_callback)
                _st["prompt_opt"] = prompt

                # Step 2: 生成3D模型
                _st["step"] = 2
                path, ext = step2_text_to_3d(
                    sid, skey, prompt, mode,
                    on_progress=progress_callback)

                _st.update({
                    "status": "done",
                    "msg": "完成！导入中…",
                    "model_path": path,
                    "model_ext": ext,
                    "progress_percent": 100,
                    "progress_stage": "completed",
                })
            except Exception as e:
                _st.update({
                    "status": "error",
                    "msg": str(e),
                    "tb": traceback.format_exc(),
                    "progress_stage": "failed",
                })

        threading.Thread(target=run, daemon=True).start()
        self._timer = context.window_manager.event_timer_add(
            0.5, window=context.window)  # 缩短刷新间隔到0.5秒
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        p = context.scene.tianyuan_props

        # 更新所有进度属性
        p.status_msg = _st["msg"]
        p.step_num   = _st["step"]
        p.progress_percent = _st.get("progress_percent", 0)
        p.progress_stage = _st.get("progress_stage", "idle")
        p.queue_position = _st.get("queue_position", 0)
        p.elapsed_time = _st.get("elapsed_time", "00:00")
        p.download_size = _st.get("download_size", "")

        if _st["prompt_opt"]:
            p.prompt_opt = _st["prompt_opt"]
        context.area.tag_redraw()
        s = _st["status"]

        if s == "done":
            self._stop(context)
            p.progress_percent = 95
            p.progress_stage = "importing"
            fp, ext = _st["model_path"], _st["model_ext"]
            try:
                if ext in (".glb", ".gltf"):
                    bpy.ops.import_scene.gltf(filepath=fp)
                elif ext == ".fbx":
                    bpy.ops.import_scene.fbx(filepath=fp)
                else:
                    try:
                        bpy.ops.import_scene.obj(filepath=fp)
                    except AttributeError:
                        bpy.ops.wm.obj_import(filepath=fp)
                p.status_msg = "✅ 3D模型已导入！"
                p.step_num   = 0
                p.progress_percent = 100
                p.progress_stage = "completed"
                self.report({'INFO'}, "天元归一生成成功！")
            except Exception as e:
                p.status_msg = "导入失败：" + str(e)[:60]
                p.progress_stage = "failed"
                self.report({'ERROR'}, str(e))
            return {'FINISHED'}
        elif s == "error":
            self._stop(context)
            tb = _st.get("tb", "")
            if tb:
                print("═"*50 + "\n天元归一 错误：\n" + tb + "\n" + "═"*50)
            p.status_msg = "❌ " + _st["msg"].split("\n")[0][:80]
            p.step_num   = 0
            p.progress_stage = "failed"
            self.report({'ERROR'}, _st["msg"])
            return {'CANCELLED'}
        return {'PASS_THROUGH'}

    def _stop(self, context):
        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None


class Tianyuan_OT_SetInput(Operator):
    bl_idname = "tianyuan.set_input"
    bl_label  = "使用预设"
    text:      StringProperty()
    def execute(self, context):
        context.scene.tianyuan_props.user_input = self.text
        return {'FINISHED'}


# 朝代到建筑类型推荐映射
DYNASTY_BUILDING_MAP = {
    "唐": {"庙宇": "佛寺正殿", "塔楼": "木塔", "宫殿": "宫殿建筑"},
    "宋": {"庙宇": "佛寺大殿", "亭台": "凉亭", "塔楼": "砖塔", "楼阁": "楼阁建筑"},
    "元": {"庙宇": "佛寺", "宫殿": "宫殿", "民居": "民居"},
    "明": {"宫殿": "皇家宫殿", "城关": "城楼", "民居": "四合院"},
    "清": {"宫殿": "皇家宫殿", "城关": "城楼", "民居": "四合院", "亭台": "凉亭"},
    "不限": {"庙宇": "寺庙", "宫殿": "建筑", "亭台": "亭子", "塔楼": "塔", "城关": "门楼", "民居": "民居"},
}

# 屋顶推荐映射
BUILDING_ROOF_MAP = {
    ("庙宇", "唐"): "庑殿顶",
    ("宫殿", "唐"): "歇山顶",
    ("宫殿", "明"): "庑殿顶",
    ("宫殿", "清"): "庑殿顶",
    ("亭台", "宋"): "攒尖顶",
    ("塔楼", "唐"): "攒尖顶",
}


class Tianyuan_OT_CombineInput(Operator):
    bl_idname = "tianyuan.combine_input"
    bl_label  = "组合输入"
    bl_options = {'REGISTER'}

    def execute(self, context):
        p = context.scene.tianyuan_props

        dynasty = p.dynasty
        building_type = p.building_type
        roof_type = p.roof_type
        material = p.material

        # 生成描述
        parts = []

        # 添加朝代
        if dynasty != "不限":
            parts.append(f"{dynasty}代")

        # 获取推荐建筑名称
        building_name = DYNASTY_BUILDING_MAP.get(dynasty, {}).get(building_type, building_type)
        parts.append(building_name)

        # 添加屋顶形式
        parts.append(f"{roof_type}")

        # 建议默认添加重檐
        if building_type in ["宫殿", "塔楼"]:
            parts.insert(2, "重檐")

        # 添加工艺
        parts.append(f"{material}")

        # 常见构件补充
        if "庑殿" in roof_type or "歇山" in roof_type:
            parts.append("翘角飞檐")
        if "黄琉璃瓦" in material:
            parts.append("红柱")
        elif "灰瓦" in material:
            parts.append("红柱")

        # 生成最终描述
        description = "，".join(parts)

        p.user_input = description
        return {'FINISHED'}


class Tianyuan_OT_OpenURL(Operator):
    bl_idname = "tianyuan.open_url"
    bl_label  = "打开"
    url:       StringProperty()
    def execute(self, context):
        import webbrowser; webbrowser.open(self.url)
        return {'FINISHED'}


class Tianyuan_OT_ImportLocal(Operator):
    bl_idname    = "tianyuan.import_local"
    bl_label     = "导入本地文件"
    bl_options   = {'REGISTER', 'UNDO'}
    filepath:    StringProperty(subtype='FILE_PATH')
    filter_glob: StringProperty(default="*.obj;*.glb;*.gltf;*.fbx", options={'HIDDEN'})
    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {'RUNNING_MODAL'}
    def execute(self, context):
        fp  = self.filepath
        ext = os.path.splitext(fp)[1].lower()
        try:
            if ext in ('.glb', '.gltf'):
                bpy.ops.import_scene.gltf(filepath=fp)
            elif ext == '.fbx':
                bpy.ops.import_scene.fbx(filepath=fp)
            else:
                try:    bpy.ops.import_scene.obj(filepath=fp)
                except AttributeError: bpy.ops.wm.obj_import(filepath=fp)
            context.scene.tianyuan_props.status_msg = "✅ 已导入：" + os.path.basename(fp)
            self.report({'INFO'}, "导入成功")
        except Exception as e:
            self.report({'ERROR'}, str(e))
        return {'FINISHED'}


# ══════════════════════════════════════════════════════════════
# Panel
# ══════════════════════════════════════════════════════════════

class Tianyuan_PT_Main(Panel):
    bl_label      = "天元归一"
    bl_idname     = "Tianyuan_PT_Main"
    bl_space_type = 'VIEW_3D'
    bl_region_type= 'UI'
    bl_category   = "天元归一"

    def draw(self, context):
        L = self.layout
        p = context.scene.tianyuan_props
        running = (_st["status"] == "running")

        box = L.box()
        box.label(text="腾讯云密钥", icon='KEYINGSET')
        box.prop(p, "secret_id",  text="SecretId")
        box.prop(p, "secret_key", text="SecretKey")
        r0 = box.row(align=True)
        op1 = r0.operator("tianyuan.open_url", text="获取密钥", icon='URL')
        op1.url = "https://console.cloud.tencent.com/cam/capi"
        col = box.column(align=True)
        col.label(text="需开通（免费）：", icon='INFO')
        op2 = col.operator("tianyuan.open_url", text="① 混元大模型（Step1）", icon='URL')
        op2.url = "https://console.cloud.tencent.com/hunyuan"
        op3 = col.operator("tianyuan.open_url", text="② 混元生3D（Step2）", icon='URL')
        op3.url = "https://console.cloud.tencent.com/ai3d"

        L.separator()

        box2 = L.box()
        box2.label(text="建筑描述（中文）：", icon='TEXT')

        # 在输入框下方显示输入提示
        box2.label(text="输入要点：朝代+建筑类型+屋顶+材质", icon='INFO')
        box2.prop(p, "user_input", text="")

        # 预设按钮（简洁显示）
        box2.label(text="快速示例：")
        grid = box2.grid_flow(row_major=True, columns=2, even_columns=True)
        for txt, lbl in PRESETS:
            op = grid.operator("tianyuan.set_input", text=lbl)
            op.text = txt

        L.separator()

        box3 = L.box()
        box3.prop(p, "mode_3d", text="生成精度")

        L.separator()

        step = _st["step"] if running else 0
        if running or p.step_num > 0:
            box4 = L.box()
            box4.label(text="生成流程：", icon='SEQUENCE')

            # 进度条可视化
            col_progress = box4.column(align=True)
            row_progress = col_progress.row(align=True)
            row_progress.alignment = 'EXPAND'

            # 进度条背景
            bar = row_progress.progress(
                factor=p.progress_percent / 100.0,
                text=f"{p.progress_percent}%"
            )

            # 阶段信息
            col2 = box4.column(align=True)
            for i, lbl in enumerate(["优化3D提示词", "文字转3D模型"], 1):
                r = col2.row()
                if step > i:
                    r.label(text=f"  ✓  Step {i}/2  {lbl}", icon='CHECKMARK')
                elif step == i:
                    r.label(text=f"  ▶  Step {i}/2  {lbl}", icon='TIME')
                else:
                    r.label(text=f"  ○  Step {i}/2  {lbl}", icon='REMOVE')

            # 详细进度信息
            if running:
                row_detail = box4.row(align=True)
                row_detail.label(text=f"阶段: {p.progress_stage}", icon='INFO')
                if p.queue_position > 0:
                    row_detail = box4.row(align=True)
                    row_detail.label(text=f"队列位置: {p.queue_position}", icon='QUEUE')
                if p.elapsed_time and p.elapsed_time != "00:00":
                    row_detail = box4.row(align=True)
                    row_detail.label(text=f"已用时间: {p.elapsed_time}", icon='TIME')
                if p.download_size:
                    row_detail = box4.row(align=True)
                    row_detail.label(text=f"下载: {p.download_size}", icon='DOWNARROW_HLT')

        box5 = L.box()
        icon = ('TIME' if running else
                'CHECKMARK' if '✅' in p.status_msg else
                'ERROR'     if '❌' in p.status_msg else 'INFO')
        box5.label(text=p.status_msg[:72], icon=icon)

        if p.prompt_opt:
            box6 = L.box()
            box6.label(text="优化后提示词：", icon='WORDWRAP_ON')
            txt, line = p.prompt_opt, ""
            for word in txt.split():
                if len(line) + len(word) + 1 > 55:
                    box6.label(text="  " + line)
                    line = word
                else:
                    line = (line + " " + word).strip()
            if line:
                box6.label(text="  " + line)

        L.separator()
        row2 = L.row()
        row2.scale_y = 1.8
        row2.enabled = not running
        row2.operator("tianyuan.run",
            text="⏳ 生成中，请等待…" if running else "🚀 一键生成建筑3D",
            icon='RENDER_STILL')
        if running:
            L.label(text="生成期间可正常操作Blender", icon='INFO')

        L.separator()
        box7 = L.box()
        box7.label(text="手动导入：", icon='IMPORT')
        box7.operator("tianyuan.import_local", text="选择 OBJ / GLB / FBX", icon='FILEBROWSER')


# ══════════════════════════════════════════════════════════════
# Registration
# ══════════════════════════════════════════════════════════════

classes = [TianyuanProps, Tianyuan_OT_Run, Tianyuan_OT_SetInput,
           Tianyuan_OT_CombineInput, Tianyuan_OT_OpenURL, Tianyuan_OT_ImportLocal, Tianyuan_PT_Main]


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.tianyuan_props = PointerProperty(type=TianyuanProps)
    print("✓ 天元归一 v4 已加载")


def unregister():
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    del bpy.types.Scene.tianyuan_props


if __name__ == "__main__":
    register()
