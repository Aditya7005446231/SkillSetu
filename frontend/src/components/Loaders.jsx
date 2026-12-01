import { LoaderCircle, Sparkles } from 'lucide-react'

export function InlineLoader({ label = 'Loading...' }) {
  return (
    <div className="cb-inline-loader" role="status" aria-live="polite">
      <LoaderCircle className="spin" size={18} />
      <span>{label}</span>
    </div>
  )
}

export function CardSkeletonGrid({ count = 4 }) {
  return (
    <div className="cb-skeleton-grid" role="status" aria-label="Loading opportunities">
      {Array.from({ length: count }).map((_, idx) => (
        <div className="cb-card cb-skeleton-card" key={idx}>
          <div className="cb-skeleton-row" style={{ justifyContent: 'space-between' }}>
            <div className="cb-skeleton cb-skeleton-title" />
            <div className="cb-skeleton cb-skeleton-pill" />
          </div>
          <div className="cb-skeleton cb-skeleton-sub" />
          <div className="cb-skeleton-chips">
            <div className="cb-skeleton cb-skeleton-chip" />
            <div className="cb-skeleton cb-skeleton-chip" />
            <div className="cb-skeleton cb-skeleton-chip" />
          </div>
          <div className="cb-skeleton cb-skeleton-bar" />
        </div>
      ))}
    </div>
  )
}

export function RoadmapSkeleton() {
  return (
    <div className="cb-skeleton-stack" role="status" aria-label="Building learning roadmap">
      <div className="cb-card cb-skeleton-card">
        <div className="cb-skeleton cb-skeleton-title" style={{ width: '42%' }} />
        <div className="cb-skeleton cb-skeleton-sub" style={{ width: '68%' }} />
        <div className="cb-skeleton cb-skeleton-bar" style={{ marginTop: '14px' }} />
      </div>
      <div className="cb-card cb-skeleton-card">
        <div className="cb-skeleton cb-skeleton-title" style={{ width: '35%' }} />
        <div className="cb-skeleton cb-skeleton-sub" style={{ width: '80%' }} />
        <div className="cb-skeleton cb-skeleton-sub" style={{ width: '58%' }} />
      </div>
    </div>
  )
}

export function AgentThinkingLoader() {
  return (
    <div className="cb-agent-loader" role="status" aria-live="polite">
      <div className="cb-agent-loader-icon">
        <Sparkles size={15} />
      </div>
      <div className="cb-agent-loader-body">
        <span className="cb-agent-loader-text">Coach Agent is planning and running tools</span>
        <span className="cb-typing-dots" aria-hidden="true">
          <span />
          <span />
          <span />
        </span>
      </div>
    </div>
  )
}
