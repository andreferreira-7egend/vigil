import {
  CircleCheck,
  CircleDot,
  CircleSlash,
  CircleX,
  Clock,
  Eye,
  LoaderCircle,
  type LucideIcon,
} from 'lucide-react'
import { formatDuration } from './api'
import type { EventStatus, ItemSummary } from './types'

export type StatusInfo = {
  label: string
  icon: LucideIcon
  spin?: boolean
  userSettable: boolean
  inInbox: boolean
}

export const STATUS_META: Record<EventStatus, StatusInfo> = {
  pending: {
    label: 'Pending',
    icon: CircleDot,
    userSettable: true,
    inInbox: true,
  },
  in_progress: {
    label: 'Running',
    icon: LoaderCircle,
    spin: true,
    userSettable: false,
    inInbox: true,
  },
  review: {
    label: 'Review',
    icon: Eye,
    userSettable: true,
    inInbox: true,
  },
  failed: {
    label: 'Failed',
    icon: CircleX,
    userSettable: false,
    inInbox: true,
  },
  done: {
    label: 'Done',
    icon: CircleCheck,
    userSettable: true,
    inInbox: false,
  },
  ignored: {
    label: 'Ignored',
    icon: CircleSlash,
    userSettable: true,
    inInbox: false,
  },
}

export const USER_STATUSES: EventStatus[] = ['pending', 'review', 'done', 'ignored']

export function isUserStatus(status: string): status is EventStatus {
  return status === 'pending' || status === 'review' || status === 'done' || status === 'ignored'
}

export function settlingSecondsLeft(
  item: Pick<ItemSummary, 'status' | 'ready_at'>,
  nowMs: number,
): number {
  if (item.status !== 'pending' || !item.ready_at) return 0
  const target = Date.parse(item.ready_at)
  if (!Number.isFinite(target) || target <= nowMs) return 0
  return Math.ceil((target - nowMs) / 1000)
}

export function StatusBadge({
  status,
  settlingSeconds = 0,
}: {
  status: EventStatus
  settlingSeconds?: number
}) {
  if (settlingSeconds > 0 && status === 'pending') {
    return (
      <span className="badge settling" title="Waiting for follow-up messages before dispatching">
        <Clock size={12} />
        Grouping · {formatDuration(settlingSeconds)}
      </span>
    )
  }
  const meta = STATUS_META[status] ?? STATUS_META.pending
  const Icon = meta.icon
  return (
    <span className={'badge ' + status}>
      <Icon size={12} className={meta.spin ? 'spin' : undefined} />
      {meta.label}
    </span>
  )
}
