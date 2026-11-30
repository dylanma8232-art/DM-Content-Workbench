"""Editable starting instructions for the four editorial steps."""

RULE_FIELDS = {
    'cleaning': ('min_length', 'dedup_mode', 'dedup_threshold', 'exclude_terms', 'remove_links', 'require_source_url', 'exclude_title_terms'),
    'analysis': ('focus', 'topics', 'evidence_count'),
    'topic': ('audience', 'focus', 'topics', 'topic_limit', 'min_topic_sources'),
}

BRIEFS = {
    'collection': '围绕本次采集任务的目标和账号定位，寻找真实作品或读者提问。优先保留能打开的原帖、原文摘录和具体问题。区分作者说法与读者评论。视频优先使用能核对的字幕或转写。没有读到的内容不要补写，无法确认出处时说明缺口。',
    'cleaning': '按输入顺序逐条检查本批素材，原始编号不变。保留与项目关注点相关、能看出具体场景或具体困难的记录，保留项的 reason 填“保留”。对广告、空内容和同一作品的重复副本，在 reason 写出剔除原因。不同读者独立表达同一困难属于多份证据，应分别保留。',
    'analysis': '从保留的素材中回答：谁在什么场景遇到什么问题？哪些说法有原文支持？哪些只有转述或还需要验证？优先关注项目设置中的关键词，同时识别同义表达。每个发现都要能指回本批素材，引用时保留原话。',
    'topic': '面向项目的目标读者批量提出候选题。一个题解决一个具体问题，合并仅仅换了说法的重复题。给出读者愿意点开的切入点、读完得到什么、为什么值得做，以及支持这个判断的素材编号。有几条可靠候选就交几条，前三名由工作台从完整候选池中展示。',
}
