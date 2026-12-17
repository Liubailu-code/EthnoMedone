/** Examples follow the active fixture family. SQLite demos intentionally use other IDs. */
export function examples(data) {
  const sqlite = data.backend === 'sqlite-baseline';
  const synthetic = data.data_mode === 'synthetic' || data.snapshot?.data_kind === 'synthetic';
  const demoGraph = synthetic && !sqlite;
  const names = demoGraph ? ['合成甲药', '合成乙药', '合成丙药'] :
    synthetic ? ['黄芩', '黄连'] : ['黄芩', '黄连', '甘草'];
  const ids = demoGraph ? ['H0000001', 'H0000002'] : ['H0003668', 'H0001115'];
  const label = synthetic ? `演示数据模式（合成样例 · ${sqlite ? 'SQLite' : 'Neo4j'}）` :
    sqlite ? '历史数据模式（SQLite 子集）' : '已连接知识图谱';
  return { sqlite, synthetic, demoGraph, ids, names, label };
}
