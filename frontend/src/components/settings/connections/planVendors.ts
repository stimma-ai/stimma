import type { PlanKind, PlanStatus } from '../../../composables/useAIConnections'
import { formatMessageTime } from '../../../utils/timeFormat'

export interface PlanVendor {
  name: string
  /** ProviderBrandIcon id. */
  icon: string
  /** The vendor program Stimma runs, when there is one. */
  program?: string
  /** Whose plan pays: "Uses your {plan} plan". */
  plan: string
  /** The sign-in button. OpenAI's brand rules fix ChatGPT's wording. */
  signIn: string
  description: string
  /** Which of the vendor's plans work, on the setup tile. */
  tiers: string
  /** Stimma signs in on its own, even when the program on this computer is already signed in. */
  ownSignIn?: boolean
}

export const PLAN_VENDORS: Record<PlanKind, PlanVendor> = {
  claude: {
    name: 'Claude',
    icon: 'anthropic',
    program: 'Claude Code',
    plan: 'Claude',
    signIn: 'Sign in with Claude',
    description: 'Uses your Claude plan via Claude Code.',
    tiers: 'Pro or Max plan',
    ownSignIn: true,
  },
  chatgpt: {
    name: 'ChatGPT',
    icon: 'chatgpt',
    plan: 'ChatGPT',
    signIn: 'Continue with ChatGPT',
    description: 'Uses your ChatGPT Plus or Pro plan.',
    tiers: 'Plus or Pro plan',
  },
  antigravity: {
    name: 'Antigravity',
    icon: 'google',
    program: 'Antigravity',
    plan: 'Google AI',
    signIn: 'Sign in with Google',
    description: 'Uses your Google AI plan via Antigravity.',
    tiers: 'Google AI plan',
  },
}

/** When a plan limit resets: "4:10 PM" today, a date and time otherwise. */
export function formatResetTime(iso: string | null | undefined): string {
  return iso ? formatMessageTime(iso) : ''
}

export function accountLine(status: PlanStatus | undefined): string {
  if (!status) return ''
  const plan = status.plan ? `${status.plan} plan` : ''
  return [status.account, plan].filter(Boolean).join(' · ')
}

/** The program was found on this computer (not one Stimma installed). */
export function programFound(status: PlanStatus | undefined): boolean {
  const source = status?.program?.source
  return source === 'own' || source === 'desktop'
}
