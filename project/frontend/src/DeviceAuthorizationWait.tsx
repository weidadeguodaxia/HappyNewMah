import { useContext, useEffect, useState } from "react";
import { LoaderCircle } from "lucide-react";
import { PlatformEvents } from "./platformEvents";

// This component only observes local-client approvals. It cannot approve them
// and never holds a chat turn open after its actual server-side run has ended.
export default function DeviceAuthorizationWait() {
  const { waits, serverTime, receivedAt, available, connected } = useContext(PlatformEvents);
  const [clock, setClock] = useState(Date.now());
  const skew = serverTime ? Date.parse(serverTime) - receivedAt : 0;
  useEffect(() => {
    if (!waits.length) return;
    setClock(Date.now());
    const tick = setInterval(() => setClock(Date.now()), 1000);
    return () => clearInterval(tick);
  }, [waits.length]);
  return (
    <>
      {waits.map((wait) => {
        const remaining = Math.max(
          0,
          Math.min(
            60,
            Math.ceil((Date.parse(wait.deadline) - clock - skew) / 1000),
          ),
        );
        return (
          <div
            key={wait.taskId}
            className="device-authorization-wait panel-inset"
            role="region"
            aria-label="电脑端授权等待"
          >
            <LoaderCircle size={18} className="spin" aria-hidden="true" />
            <div>
              <strong>
                {wait.deviceName} ·{" "}
                {remaining > 0 && !wait.cancelRequested
                  ? "你的电脑有授权请求"
                  : wait.cancelRequested ? "正在取消授权请求" : "授权等待已到期"}
              </strong>
              <p>
                {remaining > 0 && !wait.cancelRequested
                  ? `请在客户端允许本次操作，剩余 ${remaining} 秒。从请求发起起最多等待 1 分钟，批准后助手自动继续。`
                  : wait.cancelRequested
                    ? "已请求取消，正在核对电脑端结果。不会自动重复执行。"
                    : "授权期限已到，正在核对电脑端结果。不会自动重复执行。"}
              </p>
              {(!available || !connected) && <p>暂时无法读取授权状态，正在重新连接。</p>}
            </div>
          </div>
        );
      })}
    </>
  );
}
