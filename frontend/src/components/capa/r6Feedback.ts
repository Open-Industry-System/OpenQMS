// Only source-neutral editing instructions cross the task boundary. Show the
// exact interpretation before sending, and never put the draft in task text.
const preferences = [
  ['concise', '精简表述', /精简|简短|简洁|简要|简练|缩短|太长|啰嗦|少一点|简化|更短/],
  ['detail', '展开细节', /展开|详细|细化|具体|细节|详尽|太短/],
  ['bullets', '分条说明', /分条|分点|列出|列表|逐条|条列|分步/],
  ['simple', '通俗易懂', /通俗|易懂|简单|白话|看不懂|直白/],
  ['verify', '补充验证方法', /验证|核验|查证|检查方法|检验方法|验收/],
  ['prevention', '突出预防', /预防|防止|防错|防范|复发|再发/],
  ['actionable', '明确执行步骤', /落地|执行|操作|步骤|可行|实施|行动/],
  ['alternative', '换个角度', /换个|换一|换种|换角度|其他|其它|重新分析|重写|重做|再来|另一个|别的|另外|再想|再找|再分析|还有.{0,5}(?:根因|原因|可能)|不满意/],
  ['evidence', '说明依据', /依据|证据|支撑|支持|反证|因果/],
  ['risk', '说明风险', /风险|隐患|后果|影响/],
] as const;

export function interpretFeedback(text: string) {
  const matches = preferences.filter(([, , pattern]) => pattern.test(text));
  const keys = matches.map(([key]) => key);
  const error = !text.trim() ? ''
    : /不要|不用|无需|避免|去掉|删除|别再|不需要/.test(text) ? '请直接说明希望保留或加强的方向。'
    : !keys.length ? '未识别修改方向，请尝试精简、分条、换个角度或补充验证。'
    : keys.length > 4 ? '一次最多选择四个修改方向。'
    : keys.includes('concise') && keys.includes('detail') ? '请在精简和展开细节中选择一个方向。'
    : '';
  return { error, label: matches.map(([, label]) => label).join('、'), commands: keys.join(',') };
}
