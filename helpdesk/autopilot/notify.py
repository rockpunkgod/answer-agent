"""Alert mail when the program is unsure (警告) or something failed (报错).

Every WARN / ERROR event is put in one of the categories below. Each mail is a
fix ticket (user, 11-21): what happened, which step, our side or outside, the
likely causes, how to check, how to fix, the question's state and recent
records, the code location for exceptions, links into the workbench and the
build. Student names, the student's own words and phone numbers are replaced
before anything is mailed. The same category for the same question is mailed
at most once an hour. Runs in the service process, never holds anything up.
Any mailbox that allows SMTP login with an authorization code / app password
works; common ones get their server from the address.
"""
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr
import json
import logging
import os
from pathlib import Path
import re
import smtplib
import ssl
import subprocess
import sys
import threading
import time

log = logging.getLogger('autopilot')

ADDRESS = re.compile(r'^[^@\s,，;；]+@[^@\s,，;；]+\.[^@\s,，;；]+$')
# Domain -> (SMTP server, port). 465 = SSL from the start; other ports use STARTTLS.
PRESETS = {
    'gmail.com': ('smtp.gmail.com', 465), 'googlemail.com': ('smtp.gmail.com', 465),
    'qq.com': ('smtp.qq.com', 465), 'foxmail.com': ('smtp.qq.com', 465), 'vip.qq.com': ('smtp.qq.com', 465),
    '163.com': ('smtp.163.com', 465), '126.com': ('smtp.126.com', 465), 'yeah.net': ('smtp.yeah.net', 465),
    '139.com': ('smtp.139.com', 465), 'sina.com': ('smtp.sina.com', 465), 'aliyun.com': ('smtp.aliyun.com', 465),
    'yahoo.com': ('smtp.mail.yahoo.com', 465), 'icloud.com': ('smtp.mail.me.com', 587), 'me.com': ('smtp.mail.me.com', 587),
    'outlook.com': ('smtp-mail.outlook.com', 587), 'hotmail.com': ('smtp-mail.outlook.com', 587),
    'live.com': ('smtp-mail.outlook.com', 587),
}
# How each provider calls the password used here.
CODE_NAMES = {'smtp.gmail.com': 'Gmail 的“应用专用密码”（需先开两步验证）',
              'smtp.qq.com': 'QQ 邮箱的“授权码”（设置 → 账号 → 开启 SMTP 服务后生成）',
              'smtp.163.com': '163 邮箱的“授权码”（设置 → POP3/SMTP/IMAP → 开启 SMTP 服务后生成）',
              'smtp.126.com': '126 邮箱的“授权码”（设置 → POP3/SMTP/IMAP → 开启 SMTP 服务后生成）'}

SIDES = {'ours': '程序这边', 'outside': '外部（网络、模型服务、配置、有人在用企业微信窗口、学生没发全）',
         'either': '两边都有可能，按“怎么查”分清'}


def _c(code, level, label, pattern, side, where, causes, check, fix):
    return dict(code=code, level=level, label=label, pattern=pattern, side=side, where=where,
                causes=causes, check=check, fix=fix)


# First match wins; the level here is what the mail says, whatever level the
# event was logged at. 报错 = it failed, or is stuck until a person looks;
# 警告 = the program was unsure or fell back to a second-best way and carried on.
# A new kind of WARN / ERROR event gets its own entry here.
CATEGORIES = [
    _c('mail', None, '提醒邮件自己没发出去（不发邮件）', r'提醒邮件', 'outside', '', '', '', ''),
    _c('failed', 'ERROR', '题目失败：重试用完、超过答题时限仍没答出', r'已标记失败', 'either',
       '模型流水线 pipeline._retry_later（判题、作答）',
       '模型接口一直出错（网络、DeepSeek 故障、超时），或程序在这道题上反复抛同一个异常',
       '看“题目现在”的最后错误；运行日志按题号筛，看每次重试的错误是否相同',
       '都是网络类 → 查网络和代理（设置 → 模型本机代理端口）；同一个程序异常 → 按出错位置修代码，修好后在工作台对这道题点“重新生成”'),
    _c('answer_late', 'ERROR', '答完超时', r'还没答完（时限', 'either',
       '整条链路：判题 → 作答 → 发送（scheduler.watch_deadlines 记的）',
       '卡在哪个状态就是哪一步慢：CLASSIFYING / ANSWERING 是模型慢或在重试；SENDING 是发送一直被打断（窗口被切走、找不到群、回读核对不上）',
       '看“题目现在”的状态，再看“最近的记录”里重复最多的那条',
       'SENDING 且记录里多是 GROUP_CHANGED → 有人在用企业微信窗口，程序让着；多是回读核对不上 → 查 delivery 的回读比对；模型慢 → 看各步耗时'),
    _c('model_key', 'ERROR', 'DeepSeek 用不了：Key 缺失、无效或余额不足', r'DEEPSEEK_API_KEY_MISSING|HTTP_401|HTTP_402', 'outside',
       'DeepSeek 接口（brain / model_transport）', 'Key 没填、填错、过期，或账户余额不足（HTTP_402）',
       '设置 → DeepSeek Key → 测试连接；总览看余额', '重新填 Key 或充值；保存后等着的题会自动重试'),
    _c('window_error', 'ERROR', '程序异常：窗口任务出错', r'窗口任务出错', 'ours',
       '窗口调度内核 scheduler（读群、发送、补语境等窗口任务）', '程序代码异常（bug），或识别引擎（RapidOCR / onnxruntime）崩溃',
       '看下面的“出错位置”（autopilot.log 里的调用栈）',
       '按出错位置修代码；修好前同一类窗口任务会一直出错重试'),
    _c('worker', 'ERROR', '工作进程意外退出或卡住，已自动重启', r'工作进程', 'ours',
       '后台服务的看护线程 service.Supervisor', '工作进程崩溃退出，或 10 分钟没有心跳（卡死）',
       '看“出错位置”；没有的话打开 autopilot.log 看这个时间之前的最后几行',
       '崩溃 → 按调用栈修；卡死 → 找没有超时的窗口操作或模型调用'),
    _c('service_down', 'ERROR', '外部服务自动重启后仍起不来', r'仍起不来', 'outside',
       '后台服务的看护线程 keeper（搜题服务 zyb_search_api / 本地模型 Ollama）',
       '程序被卸载或移动、Python / Ollama 坏了、端口被别的程序占着、启动命令不对',
       '看“发生了什么”里的启动命令和错误；打开数据目录里的 search-service.log / ollama-service.log 看最后几行',
       '按日志修好后程序会自己再拉起（每 5 分钟试一次）；命令不对 → 设置 → 外部服务看护里填对启动命令'),
    _c('service_restart', 'WARN', '外部服务停了或卡住，已自动重启', r'已自动重启|已强制重启', 'outside',
       '后台服务的看护线程 keeper（搜题服务 zyb_search_api / 本地模型 Ollama）',
       '服务进程崩溃退出或卡死（11-21 16:28 搜题服务的 pythonw 被 Windows 判为无响应后关闭）',
       '偶尔一次不用管；反复出现 → 看数据目录里的 search-service.log / ollama-service.log',
       '反复卡死 → 查服务本身（升级 zyb_search_api、看 Ollama 版本和显存）'),
    _c('search_degraded', 'WARN', '作业帮搜题结果不可信（服务在，但之前搜到过的原题也搜不到）', r'搜题结果不可信', 'outside',
       '作业帮搜题 search.search_check：一张图搜回来的东西和照片毫不相像时，把之前确认过原题的一张照片绕过缓存再搜一次，没搜到就判为不可信（每 10 分钟最多复查一次）',
       '作业帮那边给本机降了级：zyb_search_api 是非官方客户端，每次请求换一个随机设备号。11-24 19:48 起约 20 分钟试搜了约 280 次，之后多数搜索只返回无关的小学题，/healthz 一直显示正常。降级不是全断：到 11-25 凌晨仍是几分钟好、几分钟坏，同一张照片连着三次搜回杂题，下一次又搜到了',
       '总览“作业帮找原题”一栏写着从几点起不可信、最近一次复查是几点；数据目录 zyb-search-check.json 里有复查记录（history）和用来复查的照片',
       '等它自己恢复：下一次搜题时程序会再查，恢复后照常确认原题。这期间照常去手写重搜（降级时重搜有机会搜到），仍没确认的按原卷库和印刷文字作答；这次搜题结果不留在缓存里，重新生成时会重搜。不要做成批的搜题测试；不要换设备号、IP 或请求头去绕过'),
    _c('search_failing', 'WARN', '作业帮搜题没搜成（服务在，但搜索失败）', r'搜题服务不可用', 'either',
       '作业帮搜题服务 zyb_search_api 向作业帮发请求（search-service.log 里 POST /v1/search 的状态码）',
       '请求走了代理、出口在国外被拒（11-21 服务继承了 Claude 的 HTTP_PROXY，全部 502），作业帮接口变了，或网络断了',
       '看数据目录 search-service.log 最近几行 POST /v1/search 是不是 502；看服务进程的环境里有没有 HTTP_PROXY',
       '代理问题 → 由程序重启服务（看护启动时会去掉代理变量）；接口变了 → 升级 zyb_search_api'),
    _c('needs_person', 'ERROR', '需要人处理：要在工作台决定', r'请在工作台', 'ours',
       '读消息 reader（发送中识别到老师人工回复）', '讲解正在发送时，老师又在群里人工回复了这个学生',
       '工作台打开这道题', '现在：在工作台决定剩下的段发不发。根治：让程序自己判断，不等人'),
    _c('writing_unit', 'ERROR', '有一篇作文没答出', r'作文单元.*仍待答', 'either',
       '作文批改 pipeline（逐篇作答）', '这一篇作答时模型出错',
       '看“最近的记录”里的错误类型', '网络类会自动重试；程序异常按错误修，修好后重新生成'),
    _c('ack_late', 'WARN', '回“收到”超时', r'还没回“收到”（时限', 'either',
       '判题（判断是问题之后才回“收到”）和发送', '判题慢（本地模型 / DeepSeek 慢或在重试），或窗口正被别的长回答占着',
       '“题目现在”是 READY / CLASSIFYING → 判题慢；已经过了判题 → 窗口被占',
       '判题慢 → 看模型耗时和重试；窗口被占 → 看同一时间是不是在发别的长回答'),
    _c('missed', 'WARN', '可能漏收：未读条数和读到的对不上', r'请留意是否漏收', 'ours',
       '读消息 reader（企业微信角标未读数 vs 读到的新消息）', '已读位置定得太靠后、读的时候有人滚动或切换了窗口、消息还没加载完',
       '在企业微信里看这个群这个时间前后的学生消息，和工作台题目列表对照，看有没有没进题目的',
       '确有漏收 → 群管理里对这个群“校准已读位置”；反复出现 → 查 reader 的已读位置定位'),
    _c('too_tall', 'WARN', '有一条消息太长没读全，先跳过了', r'没能读全', 'ours',
       '读消息 reader（长消息分段截图拼接）', '一条消息比聊天区还高，三次都没拼完整',
       '企业微信里看这个时间那条长消息', '把企业微信窗口拉高；反复出现 → 查 reader 的长消息拼接'),
    _c('cursor', 'WARN', '没找到已读位置，改按当前画面或首次读取规则继续', r'已读位置|未能确认视口|重新定位已读消息', 'ours',
       '读消息 reader / cursor（找上次读到的那条）', '上次读到的那条被撤回或被刷屏挤远了、聊天记录加载慢、有人在滚动窗口',
       '企业微信里对照这个群这段时间的学生消息，看有没有没进题目的',
       '确有漏收 → 校准已读位置；反复出现 → 把这个时刻存成回放案例，查 cursor 的匹配'),
    _c('send_unsure', 'WARN', '发送结果不确定：可能重复或漏发一段', r'仍无法确认|两次核对都不在群里|逐字核对不上', 'ours',
       '发送 delivery（发出后回读核对）', '发出后回读时窗口被切走、气泡没渲染完，或回读识别的文字和发出的对不上',
       '企业微信里对照这道题这个时间前后的几条，看有没有重复或缺段',
       '有重复或缺段 → 查 delivery 的回读比对（逐字核对、形近字）；没有 → 是核对太严，同样要改比对'),
    _c('no_question_text', 'WARN', '题面不全：往前没找到题面', r'没找到.*题面|往前找题面失败', 'either',
       '补语境（scheduler 往前翻聊天记录）', '学生只发了题号没发题、题面在很久之前，或往前翻时被打断',
       '企业微信里往前看这个学生之前有没有发过这道题',
       '有题面却没找到 → 查往前翻的页数和匹配；学生确实没发 → 不是程序的问题'),
    _c('genre', 'WARN', '文体核对：讲解说的文体和题面不符，已重答', r'文体核对', 'ours',
       '作文讲解（看图作答模型）+ 文体核对 writing_units.prompt_task / stated_genres',
       '作答模型把题面要求的文体看错了（11-21 #67 把“回复一封邮件”讲成投稿）',
       '工作台打开这道题，对照“发生了什么”里的题面原句和讲解开头说的文体；有“重答后仍说成”就是重答也没纠正过来',
       '重答对上了就不用管；仍不符 → 看题面原句是否读对（images 识别），或在回答规范里强调先按题面任务句定文体'),
    _c('reading_gap', 'WARN', '识别缺口：照片文字没读全或选项对不上', r'识别缺口|选项核对', 'ours',
       '照片识别 images（本地 OCR：转正、分栏）和选项核对 segments.option_mismatches',
       '照片拍歪、多栏、反光、手写盖字，本地 OCR 没读全或读串了',
       '工作台打开这道题，对照原图、识别文字和讲解里的这几题',
       '把这张图存成识别回放样本，改 images.py 的转正 / 分栏 / 识别'),
    _c('summary_check', 'WARN', '逐题核对有待查项', r'需核对（逐篇）|不拦发送', 'ours',
       '讲解生成后的逐篇检查 pipeline._answer_by_plan / segments.check_summary',
       '选项或引文与原卷有分歧、漏题、仍待定，或讲解与汇总的结论不同',
       '按事件给出的篇目和题号，对照工作台中的原图、讲解及汇总',
       '题号有误时检查题面定位；答案有分歧时核对原文和订正；仍待定时检查缺少哪段题面'),
    _c('key_conflict', 'WARN', '答案核对：讲解与老师订正、原题答案或本地按原文复核的结论存在分歧', r'答案核对', 'ours',
       '客观题作答 + 答案核对 pipeline._check_key（老师红笔订正来自看图判对错，原题答案和分析来自作业帮搜题，判定用设置里的答案核对判决模型）',
       '作答模型推错了（11-21 #95 七选五讲成 39C、40G，老师订正和原题都是 B、D）；也可能订正读错，或原题是另一个版本、原题答案本身错',
       '在工作台打开该题，对照卷面原文、事件所引依据、判定及发出的讲解',
       '判定对就不用管；“维持原答案”而原答案确实错 → 判决模型没推出来，看对应 Skill 的方法；“重写两次仍没按判定讲” → 查回答规范里汇总的要求'),
    _c('document', 'WARN', '学生发来的文件没拿到内容', r'学生发来的文件《', 'either',
       '读消息时识别文件卡片 vision._read_bands / documents.find；规划前再找一次 pipeline._resolve_documents',
       '企业微信还没把文件下载到缓存（文件较大时不会自动下载），或文件名被截断、改名后对不上',
       '看 <WXWork>\\<账号>\\Cache\\File\\<年-月>\\ 里有没有这个文件名（可能带 (1)），大小是否和卡片上一致',
       '没下载 → 在企业微信里点开一次这个文件再重新生成；对不上 → 改 documents.find 的匹配（名字截断、大小舍入）'),
    _c('vision', 'WARN', '看图没成功，改用文字识别', r'看图判对错|原图清点|作文模型未能读取', 'either',
       '看图判对错 grading（U2-Flash）/ 作文看图', '网络错误（URLError）、只拿到聊天缩略图没有原图、模型读不了图',
       '“发生了什么”里写的是 URLError 还是“只有聊天缩略图”',
       'URLError → 查网络、代理和 U2 Key；缩略图 → 查原图下载（images 缓存匹配、reader 打开照片）'),
    _c('fallback_model', 'WARN', '本地模型或话术生成不可用，已改用备用办法', r'本地意图判断不可用|本地解析学生原话不可用|写重发话术失败', 'outside',
       '本地模型（Ollama）/ DeepSeek 写话术', 'Ollama 没启动、模型没装、超时；DeepSeek 一时出错',
       '设置 → 本地模型连接 → 检查本地模型', '启动 Ollama，或装好设置里的模型'),
    _c('photo', 'WARN', '没找到照片原图', r'没找到原图|未定位到照片', 'either',
       '原图下载 reader / images（企业微信缓存匹配）', '企业微信缓存目录里没有原图（还没下载、目录设置不对、图片过期）',
       '设置 → 识别 → 企业微信文件目录是否正确；在企业微信里点开这张图',
       '目录不对 → 改设置；反复找不到 → 查 images 的缩略图匹配'),
    _c('sender_unknown', 'WARN', '已收消息但发送者未识别', r'发送者未识别', 'ours',
       '消息发送者识别 vision / reader（跨屏拼接和名字行 OCR）',
       '聊天窗口中的名字被截断或局部 OCR 未识别；消息内容已保留，未猜测归属',
       '按提醒中的消息号和群名，核对企业微信原消息的发送者；图片缩略图保存在数据目录 thumbs',
       '确认发送者后由维护人员处理该条消息；反复发生时检查跨屏重合及姓名行识别'),
    _c('record', 'WARN', '转发的聊天记录没读出', r'聊天记录', 'ours',
       '转发聊天记录 records', '聊天记录弹窗没打开，或打开了没读出内容',
       '企业微信里打开这条转发的聊天记录看是否正常', '查 records 的弹窗识别'),
    _c('group_missing', 'WARN', '在企业微信里找不到群', r'GROUP_NOT_FOUND|找不到这个群', 'outside',
       '企业微信窗口 wecom / scheduler（按群名找会话）', '企业微信没开或最小化、群改了名、侧栏里搜不到',
       '企业微信是否开着可见；群管理里的群名和企业微信里是否一字不差',
       '改群名设置，或把企业微信窗口恢复；反复出现且窗口正常 → 查 vision 的侧栏识别'),
    _c('send_retry', 'WARN', '发送出错，稍后重试', r'发送出错|回“收到”失败', 'either',
       '发送 delivery / scheduler', 'GROUP_CHANGED_*：有人切换了企业微信会话；COMPOSER_*：输入框没清空或找不到；TYPED_TEXT_NOT_VISIBLE：打的字没显示',
       '看“发生了什么”里的错误码', 'GROUP_CHANGED 是人在用窗口，程序会等；其他错误码反复出现 → 查 delivery 的输入框处理'),
    _c('model_retry', 'WARN', '模型调用出错，稍后重试', r'^题目 #\d+：.*秒后重试', 'outside',
       '模型调用（DeepSeek / 本地模型）', '网络错误、接口超时、返回不完整（IncompleteRead）',
       '看错误类型；设置 → DeepSeek → 测试连接', '网络类会自动重试；持续出现 → 查网络和代理'),
    _c('read_retry', 'WARN', '读取出错，稍后重试', r'秒后再读|秒后重试', 'either',
       '读消息 scheduler / reader', 'GROUP_CHANGED_WHILE_READING：读的时候有人切了会话；其他错误码：窗口状态异常',
       '看“发生了什么”里的错误码', '人在用窗口会自己恢复；其他错误码反复出现 → 查 reader'),
    _c('archive', 'WARN', '整理归档失败', r'整理失败', 'outside',
       '非值守整理 archive', '归档开着但没填仓库目录，或 git 提交 / 推送失败',
       '设置 → 非值守整理归档', '填好目录，或关掉归档'),
]
OTHER = {lv: _c('other_' + lv.lower(), lv, '其他' + ('报错' if lv == 'ERROR' else '警告'), '', 'either',
                '还没归类', '新出现的情况，还没写进分类', '看“发生了什么”原文和运行日志',
                '在 notify.CATEGORIES 里给它归类，写上原因和修法') for lv in ('WARN', 'ERROR')}
LEVEL_NAMES = {'WARN': '警告', 'ERROR': '报错'}
STATUS_NAMES = {'COLLECTING': '收集中', 'READY': '待判断', 'CLASSIFYING': '判断中', 'NEEDS_CONTEXT': '补语境',
                'CLASSIFIED': '待作答', 'ANSWERING': '作答中', 'ANSWERED': '待发送', 'SENDING': '发送中', 'SENT': '已发送',
                'IGNORED': '非问题', 'SKIPPED': '已跳过', 'HUMAN': '人工已答', 'FAILED': '失败'}
QUIET_SECONDS = 3600     # same category, same question: one mail an hour
SETTLE_SECONDS = 30      # wait this long so one incident goes out as one mail
GIVE_UP_AFTER = 8


def classify(level, text):
    """The category dict for a WARN / ERROR event; its level None = never mailed."""
    for category in CATEGORIES:
        if re.search(category['pattern'], text or ''):
            return category
    return OTHER['ERROR' if level == 'ERROR' else 'WARN']


def categories():
    """For the settings page: what is mailed, at which level, whose side."""
    rows = [dict(level=LEVEL_NAMES[c['level']], label=c['label'], side=c['side']) for c in CATEGORIES if c['level']]
    return rows + [dict(level=LEVEL_NAMES[c['level']], label=c['label'] + '（没归进上面任何一类的）', side='either')
                   for c in OTHER.values()]


# ---- redaction: nothing personal leaves the machine -----------------------------
def _names(store):
    rows = store.all("SELECT DISTINCT student AS n FROM questions UNION SELECT DISTINCT sender FROM messages")
    names = {(r['n'] or '').strip() for r in rows}
    return sorted((n for n in names if len(n) >= 2), key=len, reverse=True)


def redact(text, names, groups):
    text = text or ''
    for name in names:
        if name in text and name not in groups:
            text = text.replace(name, '某学生')
    # A chat title read off the screen after GROUP_* is someone else's conversation.
    text = re.sub(r'(GROUP_[A-Z_]+):([^，,；;）)\n]+)',
                  lambda m: m[0] if m[2].strip() in groups else m[1] + ':（别的会话）', text)
    text = re.sub(r'（[^（）\n]{0,80}…）', '（…）', text)       # the student's own words, quoted
    return re.sub(r'\d{7,}', '…', text)                          # phone numbers and the like


def _strip_group(text, group):
    return text[len(group) + 1:] if group and text.startswith(group + '：') else text


# ---- context for the fix ---------------------------------------------------------
def build_id():
    """Which build is running: BUILD.txt next to the exe, or the checkout's commit."""
    try:
        if getattr(sys, 'frozen', False):
            return (Path(sys.executable).parent / 'BUILD.txt').read_text(encoding='utf-8').strip()[:80]
        root = Path(__file__).resolve().parents[2]
        return subprocess.run(['git', '-C', str(root), 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True,
                              timeout=10, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout.strip() + '（源码）'
    except (OSError, subprocess.SubprocessError):
        return '未知'


def _local_naive(at):
    try:
        return datetime.fromisoformat(at).astimezone().replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def code_location(log_path, at, names, groups):
    """The traceback the log has within a few seconds of the event: frames (file:line in function) and the error."""
    moment = _local_naive(at)
    if moment is None:
        return []
    try:
        with open(log_path, 'rb') as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - 2_000_000))
            lines = stream.read().decode('utf-8', 'replace').splitlines()
    except OSError:
        return []
    stamp = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)')
    best = None
    for index, line in enumerate(lines):
        m = stamp.match(line)
        if not m or index + 1 >= len(lines) or not lines[index + 1].startswith('Traceback'):
            continue
        when = datetime.strptime(m[1], '%Y-%m-%d %H:%M:%S')
        if abs((when - moment).total_seconds()) <= 5:
            best = index
    if best is None:
        return []
    frames, error = [], ''
    for line in lines[best + 2:]:
        if stamp.match(line):
            break
        frame = re.match(r'\s+File "([^"]+)", line (\d+), in (\S+)', line)
        if frame:
            path = frame[1].replace('\\', '/')
            short = path[path.find('helpdesk/'):] if 'helpdesk/' in path else '/'.join(path.split('/')[-2:])
            frames.append(f'{short}:{frame[2]} in {frame[3]}')
        elif line and not line.startswith(' '):
            error = line
    return frames[-5:] + ([redact(error, names, groups)[:300]] if error else [])


def _question_now(store, number):
    row = store.one('SELECT status, attempts, sent_segments, answer_messages, last_error FROM questions WHERE id=?', (number,))
    if not row:
        return ''
    try:
        total = len(json.loads(row['answer_messages'] or '[]'))
    except ValueError:
        total = 0
    parts = [f'{STATUS_NAMES.get(row["status"], row["status"])}（{row["status"]}）']
    if total:
        parts.append(f'已发 {row["sent_segments"]}/{total} 段')
    parts.append(f'模型重试 {row["attempts"]} 次')
    if row['last_error']:
        parts.append(f'最后错误：{row["last_error"][:160]}')
    return '，'.join(parts)


def _recent(store, event, number, names, groups):
    if number:
        rows = store.all('SELECT at, level, text, group_name FROM events WHERE question_id=? AND id<=? ORDER BY id DESC LIMIT 8',
                         (number, event['id']))
    elif event['group_name']:
        rows = store.all("SELECT at, level, text, group_name FROM events WHERE group_name=? AND id<=? AND level!='INFO' "
                         "ORDER BY id DESC LIMIT 6", (event['group_name'], event['id']))
    else:
        rows = store.all("SELECT at, level, text, group_name FROM events WHERE id<? AND level!='INFO' ORDER BY id DESC LIMIT 4",
                         (event['id'],))
    level_names = dict(LEVEL_NAMES, INFO='信息')
    return [f'{(_local_naive(r["at"]) or datetime.now()).strftime("%H:%M:%S")} {level_names.get(r["level"], r["level"])} '
            + redact(_strip_group(r['text'], r['group_name']), names, groups)[:140] for r in reversed(rows)]


def ticket(settings, store, item, index, names, groups):
    """One alert as a fix ticket."""
    event = store.one('SELECT id, at, level, text, question_id, group_name FROM events WHERE id=?', (item['event'],))
    category = classify(item['raw_level'], event['text'] if event else '')
    if event is None:          # pruned meanwhile: what was queued is all there is
        return f'━━ {index}. [{LEVEL_NAMES[item["level"]]}] {item["label"]}\n时间：{item["at"]}\n（这条记录已从活动记录里清掉）\n'
    number, group = item['question'], event['group_name']
    when = _local_naive(event['at'])
    lines = [f'━━ {index}. [{LEVEL_NAMES[category["level"] or item["level"]]}] {category["label"]}',
             f'时间：{when.strftime("%Y-%m-%d %H:%M:%S") if when else event["at"]}'
             + (f'    题号：#{number}' if number else '') + (f'    群：{group}' if group else ''),
             '发生了什么：' + redact(_strip_group(event['text'], group), names, groups),
             '在哪一步：' + category['where'],
             '多半是：' + SIDES[category['side']],
             '可能原因：' + category['causes'],
             '怎么查：' + category['check'],
             '怎么修：' + category['fix']]
    if number:
        now = _question_now(store, number)
        if now:
            lines.append('题目现在：' + redact(now, names, groups))
    location = code_location(settings.log_path, event['at'], names, groups) if event['level'] == 'ERROR' else []
    if location:
        lines.append('出错位置（autopilot.log 的调用栈）：')
        lines += ['  ' + f for f in location]
    recent = _recent(store, event, number, names, groups)
    if recent:
        lines.append('这道题最近的记录：' if number else '同一时间附近的警告和报错：')
        lines += ['  ' + r for r in recent]
    base = f'http://127.0.0.1:{settings.web_port}/'
    links = ([f'工作台 {base}#/questions?open={number}', f'运行日志 {base}#/logs?question={number}'] if number
             else [f'运行日志 {base}#/logs'])
    lines.append('打开：' + ' · '.join(links))
    return '\n'.join(lines) + '\n'


def compose(settings, store, items):
    """One mail for a batch of alerts, 报错 first."""
    items = sorted(items, key=lambda i: (i['level'] != 'ERROR', i['event']))
    head = items[0]
    count = {lv: sum(i['level'] == lv for i in items) for lv in ('ERROR', 'WARN')}
    subject = (f'[{LEVEL_NAMES[head["level"]]}] {head["label"]}' + (f' #{head["question"]}' if head['question'] else '')
               + (f' 等 {len(items)} 条' if len(items) > 1 else ''))
    names = _names(store)
    groups = set(settings.groups) | {settings.test_group}
    tickets = '\n'.join(ticket(settings, store, item, n, names, groups) for n, item in enumerate(items, 1))
    tally = '，'.join(f'{LEVEL_NAMES[lv]} {n} 条' for lv, n in count.items() if n)
    footer = (f'\n共 {tally}。版本 {build_id()}；日志文件 {settings.log_path}。\n'
              '同一类问题、同一道题一小时内只提醒一次。学生名字、学生原话和电话号码已替换成“某学生”“…”。\n'
              '链接只能在运行程序的这台电脑上打开。\n')
    return subject, tickets + footer


# ---- mailbox --------------------------------------------------------------------
def password(settings):
    try:
        return (settings.data_dir / 'mail.key').read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def save_password(settings, value):
    path = settings.data_dir / 'mail.key'
    value = re.sub(r'\s+', '', value or '')   # Google shows app passwords as "abcd efgh ijkl mnop"
    if not value:
        path.unlink(missing_ok=True)
        return False
    temporary = path.with_suffix('.key.tmp')
    temporary.write_bytes(value.encode('utf-8'))
    os.replace(temporary, path)
    return True


def server(settings):
    """(host, port) to send through, or (None, None) when it cannot be told from the address."""
    domain = settings.mail_address.strip().rpartition('@')[2].lower()
    preset = PRESETS.get(domain, (None, None))
    host = settings.mail_smtp_host.strip() or preset[0]
    port = settings.mail_smtp_port or (preset[1] if host == preset[0] else 465)
    return (host, port) if host else (None, None)


def recipients(settings):
    listed = [a.strip() for a in re.split(r'[,，;；\s]+', settings.mail_notice_to or '') if a.strip()]
    return listed or [settings.mail_address.strip()]


def ready(settings):
    return bool(settings.mail_address.strip() and password(settings) and server(settings)[0])


def explain(error, host=None):
    if isinstance(error, smtplib.SMTPAuthenticationError):
        return ('邮箱拒绝登录：请确认填的是' + CODE_NAMES.get(host, '邮箱的授权码或应用专用密码，并已在邮箱设置里开启 SMTP')
                + '，不是登录密码')
    if isinstance(error, smtplib.SMTPNotSupportedError):
        return f'{host} 不支持加密连接，没有发送；请换成 465 端口或这个邮箱给的加密端口'
    if isinstance(error, (TimeoutError, OSError)) and not isinstance(error, smtplib.SMTPException):
        return f'连不上发信服务器 {host}（{type(error).__name__}）'
    return f'{type(error).__name__}: {error}'[:300]


def send(settings, subject, body):
    sender = settings.mail_address.strip()
    host, port = server(settings)
    context = ssl.create_default_context()
    if port == 465:
        smtp = smtplib.SMTP_SSL(host, port, timeout=30, context=context)
    else:
        smtp = smtplib.SMTP(host, port, timeout=30)
    with smtp:
        if port != 465:
            smtp.starttls(context=context)   # the code never goes out unencrypted
        smtp.login(sender, password(settings))
        message = EmailMessage()
        message['From'] = formataddr(('Answer Autopilot', sender))
        message['To'] = ', '.join(recipients(settings))
        message['Subject'] = subject
        message.set_content(body)
        smtp.send_message(message)


def test(settings):
    if not settings.mail_address.strip():
        raise ValueError('请先填写发信邮箱并保存设置')
    if not server(settings)[0]:
        raise ValueError('这个邮箱没有内置的发信服务器，请填写 SMTP 服务器并保存设置')
    if not password(settings):
        raise ValueError('请先保存授权码 / 应用专用密码')
    started = time.time()
    try:
        send(settings, 'Answer Autopilot 测试邮件',
             '这是提醒邮件的测试邮件。开启后，程序拿不准（警告）或出错（报错）时发邮件，'
             '每条写清发生了什么、在哪一步、可能原因、怎么查、怎么修。\n')
    except Exception as error:
        return dict(ok=False, error=explain(error, server(settings)[0]), seconds=round(time.time() - started, 1))
    return dict(ok=True, to=recipients(settings), seconds=round(time.time() - started, 1))


class Notifier(threading.Thread):
    """Reads new WARN / ERROR events, classifies them and mails them in batches."""

    def __init__(self, api, stopping, every=10):
        super().__init__(name='mail-notice', daemon=True)
        self.api, self.stopping, self.every = api, stopping, every

    def run(self):
        while not self.stopping.wait(self.every):
            try:
                self.tick()
            except Exception as error:       # a mail problem never stops the service
                log.warning('mail notice: %s', error)

    def tick(self, now=None):
        settings, store = self.api.settings, self.api.store
        now = now or time.time()
        if not (settings.mail_notice_enabled and ready(settings)):
            # Off: no backlog piles up. Turning it on starts from the next event.
            store.run("DELETE FROM kv WHERE key IN ('mail_notice:event','mail_notice:pending')")
            return 0
        cursor = store.get('mail_notice:event')
        if cursor is None:
            store.put('mail_notice:event', store.one('SELECT MAX(id) n FROM events')['n'] or 0)
            return 0
        rows = store.all("SELECT id, at, level, text, question_id FROM events WHERE id>? AND level IN ('WARN','ERROR') "
                         "ORDER BY id LIMIT 500", (cursor,))
        pending = store.get('mail_notice:pending') or dict(items=[], tries=0, next=0)
        quiet = store.get('mail_notice:quiet') or {}
        wanted = ('ERROR',) if settings.mail_min_level == 'ERROR' else ('ERROR', 'WARN')
        for row in rows:
            category = classify(row['level'], row['text'])
            if category['level'] not in wanted:
                continue
            number = row['question_id'] or (lambda m: int(m[1]) if m else None)(re.search(r'#(\d+)', row['text'] or ''))
            key = f'{category["code"]}:{number or ""}'
            if now - quiet.get(key, 0) < QUIET_SECONDS:
                continue
            quiet[key] = now
            pending['items'].append(dict(event=row['id'], at=row['at'], level=category['level'], raw_level=row['level'],
                                         label=category['label'], question=number, queued=now))
        if rows:
            store.put('mail_notice:quiet', {k: v for k, v in quiet.items() if now - v < QUIET_SECONDS})
            store.put('mail_notice:event', rows[-1]['id'])
            store.put('mail_notice:pending', pending)
        items = pending['items']
        if not items or now - min(i['queued'] for i in items) < SETTLE_SECONDS or pending['next'] > now:
            return 0
        try:
            send(settings, *compose(settings, store, items))
        except Exception as error:
            reason = explain(error, server(settings)[0])
            pending['tries'] += 1
            if store.get('mail_notice:error') != reason:
                store.put('mail_notice:error', reason)
                store.event('WARN', f'提醒邮件没发出去，稍后重试：{reason}')
            if pending['tries'] >= GIVE_UP_AFTER:
                store.event('WARN', f'提醒邮件重试 {pending["tries"]} 次仍未发出，这 {len(items)} 条不再发')
                pending = dict(items=[], tries=0, next=0)
            else:
                pending['next'] = now + min(600, 30 * 2 ** (pending['tries'] - 1))
            store.put('mail_notice:pending', pending)
            return 0
        if store.get('mail_notice:error'):
            store.run("DELETE FROM kv WHERE key='mail_notice:error'")
            store.event('INFO', '提醒邮件恢复正常')
        store.put('mail_notice:pending', dict(items=[], tries=0, next=0))
        log.info('mail notice: sent %d alerts', len(items))
        return len(items)
