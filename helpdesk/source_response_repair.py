"""One same-session DeepSeek repair of malformed source JSON, not an answer."""
from hashlib import sha256
import json
from pathlib import Path

from .question_matching import decode_matching_text
from .storage import encode,now

STARTED='SOURCE_RESPONSE_FORMAT_REPAIR_STARTED'
DONE='SOURCE_RESPONSE_FORMAT_REPAIR_CAPTURED'


def repair_once(store,browser,task_id,capture,*,question_type,input_sha256,directory,require_running,
                enabled_question_types=(),media_sources=()):
    request_id=task_id+'-intake-format'
    details=dict(collector_task_id=task_id,request_id=request_id,input_sha256=input_sha256,
        original_text_sha256=sha256(capture['text'].encode()).hexdigest(),session_url=capture['session_url'])
    if enabled_question_types:details['enabled_question_types']=list(enabled_question_types)
    if media_sources:details['media_sources']=list(media_sources)
    prior=store.all("SELECT details FROM audit WHERE event=? AND json_extract(details,'$.collector_task_id')=?",(STARTED,task_id))
    if prior and (len(prior)!=1 or json.loads(prior[0][0])!=details):raise ValueError('SOURCE_FORMAT_REPAIR_INPUT_CHANGED')
    if not prior:
        with store.transaction():store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',(STARTED,encode(details),now()))
    prompt=('原学生消息题面识别稿无法被程序完整读取，请在本会话原图证据上校正一次结构和转录格式。'
        '这不是新的学生提问，不作答、不教学、不改材料或原图选项文字。无法确认的内容仍标REVIEW，不能猜补。'
        '只输出一个能被JSON.parse直接读取的合法JSON对象，不用Markdown或说明；所有字符串用双引号，'
        '英语原文内双引号必须转义为\\\"，换行必须转义。request_id保持下面识别稿原值。'
        'question_type必须填写实际教学模块名称；本任务启用的题型是'+
        ('、'.join(enabled_question_types) if enabled_question_types else question_type)+
        '。选择题或single_choice只是题目形式，不是教学模块；依据原图判断。不得为了符合列表改变题型，确属未支持模块则REVIEW。'
        'intent只允许NEW、FOLLOWUP、SUPPLEMENT、CORRECTION、SUBQUESTION、DISPUTE，'
        '不能填“题面识别”等处理步骤名称。按原学生消息判断意图；当前没有旧题依据就不要编造旧题ID。'
        '未明确小题而识别同一篇全部小题时，question_scope=WHOLE_MATERIAL，intent=NEW，'
        'visible_question_numbers是实际印刷题号字符串数组；questions逐题包含number、stem、options:{A,B,C,D}、unclear_fields。'
        '完形填空每题stem必须引用原文中含该空的完整句子并保留空格题号，不能留空，也不能编造题干。'
        'passage保留完整原文；选项顺序与学生原图一致。新题question_id、case_id、question_version、context_revision为null。'
        'state只能CLEAR或REVIEW，basis填写来源依据，unclear_fields列实际缺口。'
        '保留并核对原source_media_binding及其中真实ID；有多个缓存编码时核对其印刷内容是否一致。'
        '若识别稿不存在或不清楚，不得为格式正确而制造内容。下面是待校正的数据文本：\n'+capture['text'])
    if media_sources:
        prompt+='\n原请求的全部待核验来源如下；其中student_words是学生原话，files是同一消息的缓存编码。核验确属同一材料后，必须补齐source_media_binding:{state:SAME_MATERIAL,source_message_ids:[按所给顺序的全部真实ID],encoding_candidates_agree:true}。否则REVIEW，不按时间猜测。\n'+encode(list(media_sources))
    require_running();path=Path(directory)/(request_id+'.state.json')
    state=json.loads(path.read_text(encoding='utf8')) if path.exists() else {}
    fixed=browser.submit(request_id,capture['session_url'],prompt,attachments=(),
        capture_only=state.get('phase') in ('SUBMISSION_INTENT','SUBMITTED'))
    require_running()
    if fixed.get('session_url')!=capture['session_url']:raise ValueError('SOURCE_FORMAT_REPAIR_SESSION_CHANGED')
    from .ego_capture_text import structured_text
    value=decode_matching_text(structured_text(browser,request_id,fixed))
    proof=dict(**details,capture_sha256=sha256((Path(directory)/(request_id+'.answer.json')).read_bytes()).hexdigest())
    rows=store.all("SELECT details FROM audit WHERE event=? AND json_extract(details,'$.collector_task_id')=?",(DONE,task_id))
    if rows and (len(rows)!=1 or json.loads(rows[0][0])!=proof):raise ValueError('SOURCE_FORMAT_REPAIR_CAPTURE_CHANGED')
    if not rows:
        with store.transaction():store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',(DONE,encode(proof),now()))
    return value
