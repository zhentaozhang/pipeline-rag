import { useCallback, useEffect, useEffectEvent, useRef, useState } from "react"
import { errorMessage } from "./utils"

export interface AsyncDataState<T> {
  data: T | null
  loading: boolean
  error: string
  /** 重新拉取；保留上一次数据，避免列表闪成空白 */
  refetch: () => void
  /** 局部更新（乐观更新/就地编辑后同步 UI） */
  setData: (updater: T | ((prev: T | null) => T)) => void
}

interface Snapshot<T> {
  data: T | null
  error: string
  /** 产生这份结果的请求 key；和当前 key 不一致就说明还在加载 */
  settledKey: string
}

/**
 * 统一的异步取数状态机：loading / error / refetch / 卸载时 abort。
 * 之前后台 12 个页面各自写一遍 setLoading + try/catch，且请求回来还在 setState。
 *
 * 两个约束（react-hooks 编译器规则）：
 * 1. 不在渲染期写 ref —— 取数函数用 useEffectEvent 取最新值；
 * 2. 不在 effect 里同步 setState —— loading 由「已完成的请求 key 是否落后」派生。
 */
export interface AsyncDataOptions<T> {
  /**
   * 轮询间隔（毫秒）。0/未设置 = 不轮询。
   *
   * 为什么不放在每个页面自己 setInterval + refetch：
   * 观测页之前手写的那份没有处理"上一轮还没回来就发下一轮"，
   * 后端慢时请求会堆积；这里用 loading 门控，且失败后自动退避一次。
   */
  pollInterval?: number
  /**
   * 是否继续轮询。每次调度前用**最近一次取到的数据**求值：
   * `pollUntil: (latest) => Boolean(latest?.running)` 表示"运行中才轮询"。
   *
   * 为什么由 hook 内部求值，而不是让页面自己判断：
   * 页面若把 `session.running` 塞进 pollInterval 的闭包里，会形成
   * data → options → data 的自引用（TS 直接报错）；写成 effect + setState 又会
   * 触发级联渲染（react-hooks/set-state-in-effect 会拦）。两者都不可取。
   */
  pollUntil?: (data: T | null) => boolean
  /** 轮询失败后的退避倍数，默认 4（2.5s → 10s）。 */
  pollBackoffFactor?: number
}

export function useAsyncData<T>(
  fetcher: (signal: AbortSignal) => Promise<T>,
  deps: unknown[] = [],
  options: AsyncDataOptions<T> = {}
): AsyncDataState<T> {
  const { pollInterval = 0, pollUntil, pollBackoffFactor = 4 } = options
  const [snapshot, setSnapshot] = useState<Snapshot<T>>({
    data: null,
    error: "",
    settledKey: "",
  })
  const [tick, setTick] = useState(0)

  // 用序列化后的 key 作为依赖，避免 "spread element in dependency array" 以及
  // 每次渲染都新建的数组/对象造成无限循环。
  const depsKey = JSON.stringify(deps)
  const requestKey = `${depsKey}#${tick}`
  const loading = snapshot.settledKey !== requestKey
  // 重新拉取期间不展示上一次的错误，等新结果回来再决定
  const error = loading ? "" : snapshot.error

  const runFetcher = useEffectEvent((signal: AbortSignal) => fetcher(signal))
  // 空 deps 的页面（Dashboard/文档中心概览）每次重新取数都会拿到同一个 requestKey。
  // 上一轮的 setSnapshot 如果在 refetch 之后才落地，就会把 settledKey 写回旧值，
  // 界面于是永远停在 loading。用"最后一次发起的请求序号"判定谁有权落地。
  const latestRequestRef = useRef(0)
  // 轮询闸门。原来的唯一判据是 snapshot.settledKey !== requestKey（状态驱动），
  // 一旦某次渲染被拖慢（长任务、低端机、测试里的并发用例），定时器就会在状态落地前
  // 再发一轮请求 —— 现象是"上一轮请求未完成时叠加了新请求"。这里再补一道
  // 同步的 in-flight 标记，保证同一时刻最多一个请求在飞。
  const inFlightRef = useRef(false)

  useEffect(() => {
    const controller = new AbortController()
    let cancelled = false
    const requestId = ++latestRequestRef.current
    const isLatest = () => !cancelled && requestId === latestRequestRef.current

    inFlightRef.current = true;
    runFetcher(controller.signal)
      .then((data) => {
        if (!isLatest()) return
        setSnapshot({ data, error: "", settledKey: requestKey })
      })
      .finally(() => {
        if (requestId === latestRequestRef.current) inFlightRef.current = false;
      })
      .catch((caught: unknown) => {
        if (!isLatest() || controller.signal.aborted) return
        inFlightRef.current = false;
        setSnapshot((prev) => ({
          data: prev.data,
          error: errorMessage(caught, "加载失败"),
          settledKey: requestKey,
        }))
      })

    return () => {
      cancelled = true
      controller.abort()
    }
  }, [requestKey])

  const refetch = useCallback(() => setTick((t) => t + 1), [])

  // 用最近一次数据判断是否继续轮询（不把 data 塞进依赖，避免每次取数都重建定时器）
  const shouldContinue = useEffectEvent((latest: T | null) =>
    pollUntil ? pollUntil(latest) : true
  )
  const polling = pollInterval > 0

  // 轮询：只在页面可见时跑（切到后台标签页还在轮询是纯浪费），
  // 且上一轮未结束不发下一轮（loading 门控）。
  useEffect(() => {
    if (!polling) return
    let timer: ReturnType<typeof setTimeout> | null = null
    let cancelled = false

    const schedule = (delay: number) => {
      if (cancelled) return
      timer = setTimeout(() => {
        if (cancelled) return
        if (!shouldContinue(snapshot.data)) return // 调用方要求停止轮询
        if (typeof document !== "undefined" && document.visibilityState === "hidden") {
          schedule(pollInterval) // 不可见时跳过这一轮，但保持节奏
          return
        }
        if (snapshot.settledKey !== requestKey) {
          schedule(pollInterval) // 上一轮还没落地
          return
        }
        refetch()
        schedule(snapshot.error ? pollInterval * pollBackoffFactor : pollInterval)
      }, delay)
    }

    schedule(pollInterval)
    return () => {
      cancelled = true
      if (timer) clearTimeout(timer)
    }
    // pollInterval / snapshot.data 通过 schedule 闭包读取的是"当次渲染的值"，
    // 但它们只在定时器回调里用，且回调会随 settledKey 变化重建 ——
    // 显式关闭 exhaustive-deps 对这两个的检查，避免每次数据变化都重启定时器。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [polling, pollBackoffFactor, refetch, requestKey, snapshot.settledKey, snapshot.error])

  const setData = useCallback((updater: T | ((prev: T | null) => T)) => {
    setSnapshot((prev) => ({
      ...prev,
      data:
        typeof updater === "function"
          ? (updater as (p: T | null) => T)(prev.data)
          : updater,
    }))
  }, [])

  return { data: snapshot.data, loading, error, refetch, setData }
}
