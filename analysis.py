import re
from collections import defaultdict


URL = re.compile(r'(?:\b(?:https?://|www\.)|\b[\w-]+\.(?:com|org|io|net|dev)\b)[^\s，。！？；<>]*', re.I)
CLAUSE = re.compile(r'(?<=[！？!?。；;])|(?<=\.)\s+|\n+')
REQUEST = re.compile(r'请问|如何|怎样|怎么|能否|希望|需要|无法|不能|失败|[?？]|\b(?:how|why|need|cannot|unable|fails?|failed)\b')
EN_ACTION = re.compile(
    r'\b(?:how (?:do (?:i|we)|can (?:i|we)|to)|need to|unable to|cannot|failed to)\s+'
    r'([a-z][\w-]+)\s+(?:(?:the|my|our|a|an)\s+)?([a-z][\w-]{2,})(?:\s+([a-z][\w-]{2,}))?'
)
GENERIC = set('this that these those project projects tool tools model models problem problems issue issues thing something more best better'.split())
BOUNDARY = set('and but for with from the into after before using without when while that locally safely automatically reliably'.split())
ZH_PREFIX = re.compile(r'^(?:(?:请问|我想知道|我想|应该|如何|怎样|怎么|才能|可以|能否|为什么|希望|需要|我的))+')
ZH_GENERIC = {'这个项目', '这个工具', '这个模型', '这个问题', '人工智能', '使用方法', '解决问题', '相关内容'}


def context_terms(quote, title, configured):
    title = title.casefold().strip().rstrip('。.!！?？')
    for clause in CLAUSE.split(URL.sub(' ', quote.casefold())):
        clause = clause.strip()
        if title and clause.startswith(title) and clause[len(title):len(title)+1] in ('', ' ', '。', '.', '！', '!', '?', '？', '：', ':'):
            clause = clause[len(title):].lstrip(' 。.!！?？：:')
        if not REQUEST.search(clause):
            continue
        for match in EN_ACTION.finditer(clause):
            action, obj, extra = match.groups()
            if action in {'use', 'get', 'do', 'have', 'make', 'be'}:
                continue
            if extra and extra not in GENERIC | BOUNDARY and not extra.endswith('ly'):
                yield f'{action} {obj} {extra}'
            elif obj not in GENERIC | BOUNDARY:
                yield f'{action} {obj}'
        for word in re.findall(r'[\u3400-\u9fff]+', clause):
            phrase = ZH_PREFIX.sub('', word).rstrip('吗呢')
            if 4 <= len(phrase) <= 32 and phrase not in ZH_GENERIC:
                yield phrase
            for term in configured:
                if (re.fullmatch(r'[\u3400-\u9fff]{4,32}', term) and term not in ZH_GENERIC
                        and word.rstrip('吗呢').endswith(term) and REQUEST.search(word)):
                    yield term


def recommendations(materials, insights, themes):
    originals = {material['id']: material for material in materials}
    configured = defaultdict(list)
    for theme in themes:
        for ident in theme['sources']:
            configured[ident].append(theme['topic'].strip().casefold())
    groups = defaultdict(list)
    for item in insights:
        ident = item['id']
        material = originals[ident]
        quotes = [entry['text'] for entry in item.get('evidence', []) if entry.get('source_kind', 'quote') == 'quote']
        if not quotes and item.get('source_kind') != 'analysis':
            quotes = [item['quote']]
        terms = dict.fromkeys(term for quote in quotes if quote.strip() and quote in material.get('body', '')
                              for term in context_terms(quote, material['title'], configured[ident]))
        for term in terms:
            groups[term].append(ident)

    grouped = []
    signatures = set()
    for term, ids in sorted(groups.items(), key=lambda pair: -len(pair[1])):
        signature = tuple(ids)
        if len(ids) < 2 or signature in signatures:
            continue
        signatures.add(signature)
        grouped.append({
            'key': f'group-{len(grouped) + 1}', 'title': f'{term}：多份材料里的共同线索',
            'term': term, 'ids': ids, 'reason': f'{len(ids)} 份材料的原文提到了与「{term}」有关的问题或需求',
        })
        if len(grouped) >= 10:
            break
    return grouped + [
        {
            'key': str(item['id']), 'title': originals[item['id']]['title'], 'ids': [item['id']],
            'reason': ('内容解析命中关键词' if item['matched'] else '有可追溯的内容解析依据') if item.get('source_kind') == 'analysis' else ('原句命中分析关键词' if item['matched'] else '有一条可追溯原句'),
        }
        for item in insights
    ]
