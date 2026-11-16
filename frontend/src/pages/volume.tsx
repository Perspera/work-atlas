import { Empty, PageHead, Panel } from "../components/ui";

export default function VolumePage() {
  return (
    <>
      <PageHead title="单量分析" sub="待开发" />
      <Panel title="说明">
        <Empty text="单量分析正在重新设计，暂不提供固定分析页。订单组、波次与人工作业量页面仍可正常使用。" />
      </Panel>
    </>
  );
}
