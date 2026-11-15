"""One small local-model intent decision, reused by the original intake.

Only the category comes from Qwen. Source identity, question binding, versions,
permissions and delivery remain the existing pipeline's responsibility.
"""
from hashlib import sha256
import json
from pathlib import Path
from urllib.error import URLError

from .domain import Intent
from .ollama_dispatcher import OllamaConfig, api
from .storage import encode, now

EVENT = 'LOCAL_STUDENT_INTENT_CLASSIFIED'
CATEGORIES = {1:Intent.NEW, 2:Intent.FOLLOWUP, 3:Intent.SUPPLEMENT,
    4:Intent.CORRECTION, 5:Intent.SUBQUESTION, 6:Intent.DISPUTE,
    7:Intent.IRRELEVANT, 8:Intent.IRRELEVANT, 9:Intent.IRRELEVANT}


def saved(store,task_id):
    row=store.one("SELECT details FROM audit WHERE event=? AND json_extract(details,'$.collector_task_id')=? ORDER BY id DESC LIMIT 1",(EVENT,task_id))
    if row:
        value=json.loads(row[0]);category=value.get('category')
        if type(category) is int and category in CATEGORIES and value.get('intent')==CATEGORIES[category].value:
            return value


def classify(root, store, task_id, *, words, message_type, following=(), candidates=(), image_count=0):
    # A task identifies one immutable original source. The received-source gate
    # rechecks it; do not classify it a second time after its ACK/media arrive.
    existing=saved(store,task_id)
    if existing:return existing
    root = Path(root)
    config = OllamaConfig.load(root)
    guide = (root/'skills/answer-agent-source-review/references/student-intent.md').read_text(encoding='utf8')
    # No image bytes, account secrets, other students or whole old answers enter
    # this short context. Include both ends of a long literal message explicitly.
    def brief(text,limit=1000):
        return text if len(text)<=limit else text[:limit-100]+'\n[中间正文省略，仅分类意图]\n'+text[-100:]
    data = dict(student_words=brief(words), message_type=message_type, image_count=image_count,
        following_student_messages=[brief(entry['text'],200) for entry in following][-3:],
        same_student_questions=[dict(number=c['question'].get('number'),
            question_id=c['question_id'], stem=brief(c['question'].get('stem',''),120)) for c in candidates])
    # Fingerprint full literal inputs too; an unchanged source never calls the
    # model again after restart. This is evidence, not a second work queue.
    digest = sha256(encode(dict(words=words, following=following, data=data,
        guide=guide, model=config.model)).encode()).hexdigest()
    from .model_activity import begin,update
    activity=begin(root,config.model,dict(action='classify-student-intent',stage='source-review',task_id=task_id))
    schema=dict(type='object',properties={'category':dict(type='integer',enum=list(CATEGORIES))},
        required=['category'],additionalProperties=False)
    try:
        response=api(config,'/api/chat',dict(model=config.model,stream=False,think=False,format=schema,
            keep_alive=str(config.keep_alive)+'s',options=dict(temperature=0,num_ctx=config.num_ctx,num_predict=64),
            messages=[dict(role='system',content=guide),dict(role='user',content=encode(data))]))
        if response.get('done') is not True:raise ValueError('LOCAL_INTENT_RESPONSE_INCOMPLETE')
        try:value=json.loads(response['message']['content'])
        except (KeyError,TypeError,json.JSONDecodeError):raise ValueError('LOCAL_INTENT_CATEGORY_INVALID') from None
        if (not isinstance(value,dict) or set(value)!={'category'} or type(value['category']) is not int
                or value['category'] not in CATEGORIES):raise ValueError('LOCAL_INTENT_CATEGORY_INVALID')
        result=dict(collector_task_id=task_id,input_sha256=digest,category=value['category'],
            intent=CATEGORIES[value['category']].value,model=config.model,
            prompt_eval_count=response.get('prompt_eval_count'),eval_count=response.get('eval_count'))
        with store.transaction():store.execute('INSERT INTO audit(event,details,created_at) VALUES(?,?,?)',(EVENT,encode(result),now()))
        update(activity,phase='COMPLETE',state='FINISHED',result=result,
            metrics=dict(prompt_eval_count=result['prompt_eval_count'],eval_count=result['eval_count']))
        return result
    except (URLError,TimeoutError,OSError):
        update(activity,phase='COMPLETE',state='FAILED',error='LOCAL_INTENT_MODEL_UNAVAILABLE')
        raise ValueError('LOCAL_INTENT_MODEL_UNAVAILABLE') from None
    except Exception as error:
        update(activity,phase='COMPLETE',state='FAILED',error=type(error).__name__)
        raise


def apply(value, decision):
    """Carry the one category forward; web transcribes and binds, not votes."""
    if decision and isinstance(value,dict):value=dict(value,intent=decision['intent'])
    return value
