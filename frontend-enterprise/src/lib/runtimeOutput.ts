export function staffdeckRuntimeText(text: string): string {
  if (/engine initialize failed|runtime stdout closed/i.test(text)) {
    return 'StaffDeck 执行服务启动失败。请重启 StaffDeck 后重试，若仍失败请更新安装包。';
  }
  return text
    .replace(/DSH\s+Computer\s+Use/gi, 'StaffDeck Computer Use')
    .replace(/deepseek[\s_-]*harness(?:[\s_-]+runtime(?:[-_]bin)?)?|@deepseek-ai\/dsh[\w-]*|Harness\s+v[23](?:\s+engine|\s+引擎)?/gi, 'StaffDeck 执行服务')
    .replace(/HARNESS_V3_(?:ENGINE_)?ERROR/g, 'EXECUTION_FAILED');
}
