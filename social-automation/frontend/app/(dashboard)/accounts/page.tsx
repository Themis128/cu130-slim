'use client'

import { useState } from 'react'
import {
  Linkedin, Twitter, Instagram, Facebook,
  CheckCircle2, AlertCircle, Loader2, Trash2, ExternalLink,
  ChevronDown, ChevronRight, Copy, Settings2, BookOpen,
  ShieldCheck, ShieldAlert, ShieldX, Clock, RefreshCw,
  Building2, User, Plus, Send, Cloud,
} from 'lucide-react'
import { ThreadsIcon } from '@/components/ui/ThreadsIcon'

function TikTokIcon({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 24 24" fill="currentColor" xmlns="http://www.w3.org/2000/svg">
      <path d="M19.59 6.69a4.83 4.83 0 0 1-3.77-4.25V2h-3.45v13.67a2.89 2.89 0 0 1-2.88 2.5 2.89 2.89 0 0 1-2.89-2.89 2.89 2.89 0 0 1 2.89-2.89c.28 0 .54.04.79.1V9.01a6.27 6.27 0 0 0-.79-.05 6.34 6.34 0 0 0-6.34 6.34 6.34 6.34 0 0 0 6.34 6.34 6.34 6.34 0 0 0 6.33-6.34V8.69a8.18 8.18 0 0 0 4.78 1.52V6.76a4.85 4.85 0 0 1-1.01-.07z"/>
    </svg>
  )
}
import { Button } from '@/components/ui/Button'
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from '@/components/ui/Card'
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/Dialog'
import { Input } from '@/components/ui/Input'
import { Badge } from '@/components/ui/Badge'
import { Separator } from '@/components/ui/Separator'
import { Skeleton } from '@/components/ui/Skeleton'
import { PageProfileEditor } from '@/components/ui/PageProfileEditor'
import { ProfileEditor } from '@/components/ui/ProfileEditor'
import { useAccounts, useConnectAccount, useConnectBluesky, useDisconnectAccount, useScheduledPosts, useSyncBusinessAccounts, useSetBusinessAccount } from '@/hooks/useQueries'
import type { SocialAccount, Post, PostTarget } from '@/types'
import toast from 'react-hot-toast'
import Link from 'next/link'
import { formatErrorToast } from '@/lib/humanizeError'
import { accountsApi } from '@/services/api'

// ── platform metadata ─────────────────────────────────────────────────────────

interface Step {
  text: string
  note?: string
  code?: string
}

interface PlatformSetup {
  id: string
  name: string
  icon: React.ComponentType<{ className?: string }>
  color: string
  textColor: string
  description: string
  devPortalUrl: string
  scopes: string[]
  envVars: string[]
  steps: Step[]
  /** Rendered after the numbered steps when the platform's OAuth page is flaky. */
  troubleshooting?: string
}

const platforms: PlatformSetup[] = [
  {
    id: 'linkedin',
    name: 'LinkedIn',
    icon: Linkedin,
    color: 'bg-blue-600',
    textColor: 'text-blue-600',
    description: 'Professional network for B2B content',
    devPortalUrl: 'https://www.linkedin.com/developers/apps',
    scopes: ['openid', 'profile', 'email', 'w_member_social', 'w_organization_social', 'r_organization_social'],
    envVars: ['LINKEDIN_CLIENT_ID', 'LINKEDIN_CLIENT_SECRET'],
    steps: [
      {
        text: 'Go to the LinkedIn Developer Portal and sign in with your LinkedIn account.',
        code: 'https://www.linkedin.com/developers/apps',
      },
      {
        text: 'Click "Create App". Fill in App Name (e.g. "SocialAuto"), attach a LinkedIn Page, and upload a logo.',
        note: 'You must have a LinkedIn Page — create one for free if you don\'t have one.',
      },
      {
        text: 'Open the "Auth" tab of your new app. Copy the Client ID and Client Secret.',
        note: 'Click "Generate" next to Client Secret if it\'s empty.',
      },
{
        text: 'Under "OAuth 2.0 Settings", add this Redirect URL:',
        code: 'http://localhost:8083/api/v1/auth/oauth/linkedin/callback',
      },
      {
        text: 'Open the "Products" tab and request "Sign In with LinkedIn using OpenID Connect", "Share on LinkedIn", and "Community Management API".',
        note: 'Community Management API is required to post as a Company Page. Approval is instant for most products.',
      },
      {
        text: 'Save LINKEDIN_CLIENT_ID and LINKEDIN_CLIENT_SECRET in the Env Manager, then restart the API.',
      },
    ],
    troubleshooting: 'If the LinkedIn sign-in / consent page fails to load (blank page, 404 on icons.svg, or "Cannot read properties of null" in DevTools) after clicking Connect, first retry in a private/incognito window with browser extensions disabled and make sure you are signed into linkedin.com in that window. A 404 on static.licdn.com is usually a transient LinkedIn rollout bug that self-heals within minutes — wait and retry. LinkedIn also blocks headless/automated browsers, so always do the one-time Connect in a normal browser window.',
  },
  {
    id: 'twitter',
    name: 'Twitter / X',
    icon: Twitter,
    color: 'bg-sky-500',
    textColor: 'text-sky-500',
    description: 'Real-time conversations and threads',
    devPortalUrl: 'https://console.x.com',
    scopes: ['tweet.read', 'tweet.write', 'users.read', 'media.write', 'offline.access', 'dm.read', 'dm.write'],
    envVars: ['TWITTER_CLIENT_ID', 'TWITTER_CLIENT_SECRET', 'TWITTER_REDIRECT_URI'],
    steps: [
      {
        text: 'Open the X Developer Console. The X API is pay-per-use — add credits (or enable auto-recharge) under Billing, otherwise every API call returns HTTP 402.',
        code: 'https://console.x.com',
      },
      {
        text: 'Create an App (e.g. "SocialAuto"), then open App settings → "User authentication settings" → Set up.',
      },
      {
        text: 'App permissions: "Read and write and Direct message". Type of App: "Web App, Automated App or Bot" (confidential client — gives a Client Secret).',
      },
      {
        text: 'Callback URI must exactly match TWITTER_REDIRECT_URI (production shown; add http://localhost:8083/api/v1/auth/oauth/twitter/callback too for local dev). Website URL: your public site.',
        code: 'https://social.cloudless.gr/api/v1/auth/oauth/twitter/callback',
      },
      {
        text: 'Keys and Tokens → OAuth 2.0 Client ID → TWITTER_CLIENT_ID, Client Secret → TWITTER_CLIENT_SECRET.',
      },
      {
        text: 'Save the vars in the Env Manager, recreate social-api, then Connect (or reconnect) X here so the grant includes media.write.',
        note: 'Accounts connected before media.write was requested upload media with the optional OAuth 1.0a keys (TWITTER_API_KEY/SECRET + ACCESS_TOKEN/SECRET) until reconnected.',
      },
    ],
  },
  {
    id: 'instagram',
    name: 'Instagram',
    icon: Instagram,
    color: 'bg-linear-to-br from-purple-500 to-pink-500',
    textColor: 'text-pink-500',
    description: 'Visual content and Reels',
    devPortalUrl: 'https://developers.facebook.com/apps',
    scopes: ['instagram_basic', 'instagram_content_publish', 'pages_show_list'],
    envVars: ['INSTAGRAM_CLIENT_ID', 'INSTAGRAM_CLIENT_SECRET'],
    steps: [
      {
        text: 'Instagram publishing uses the Facebook / Meta developer platform. Go to Meta for Developers.',
        code: 'https://developers.facebook.com/apps',
      },
      {
        text: 'Click "Create App". Choose "Other" → "Business" type. Give it a name and attach your Meta Business account.',
      },
      {
        text: 'On the app dashboard, click "Add Product" → add "Instagram Graph API".',
      },
      {
        text: 'Go to Settings → Basic. Copy App ID → INSTAGRAM_CLIENT_ID, and App Secret → INSTAGRAM_CLIENT_SECRET.',
        note: 'Click "Show" next to App Secret — you\'ll need to re-enter your password.',
      },
{
	        text: 'Under Instagram Graph API → Settings, add this redirect URI:',
	        code: 'http://localhost:8083/api/v1/auth/oauth/instagram/callback',
	      },
      {
        text: 'Connect your Instagram Business or Creator account to your Facebook Page (required for API access).',
        note: 'Personal Instagram accounts cannot publish via API. Switch to a Creator or Business profile in the Instagram app.',
      },
      {
        text: 'Save INSTAGRAM_CLIENT_ID and INSTAGRAM_CLIENT_SECRET in the Env Manager, then restart the API.',
      },
    ],
  },
  {
    id: 'facebook',
    name: 'Facebook',
    icon: Facebook,
    color: 'bg-blue-700',
    textColor: 'text-blue-700',
    description: 'Pages and Groups management',
    devPortalUrl: 'https://developers.facebook.com/apps',
    scopes: ['pages_read_engagement', 'pages_manage_posts', 'pages_show_list'],
    envVars: ['FACEBOOK_CLIENT_ID', 'FACEBOOK_CLIENT_SECRET'],
    steps: [
      {
        text: 'Go to Meta for Developers (same portal as Instagram).',
        code: 'https://developers.facebook.com/apps',
      },
      {
        text: 'You can reuse the same app you created for Instagram, or create a new one. Either way, add the "Facebook Login" product.',
      },
{
	        text: 'Under Facebook Login → Settings, add this valid OAuth Redirect URI:',
	        code: 'http://localhost:8083/api/v1/auth/oauth/facebook/callback',
	      },
      {
        text: 'Go to Settings → Basic. Copy App ID → FACEBOOK_CLIENT_ID and App Secret → FACEBOOK_CLIENT_SECRET.',
      },
      {
        text: 'Add your Facebook Page in the app\'s "Pages" section so it can post on your behalf.',
        note: 'You must be an admin of the Page.',
      },
      {
        text: 'Save FACEBOOK_CLIENT_ID and FACEBOOK_CLIENT_SECRET in the Env Manager, then restart the API.',
      },
    ],
  },
  {
    id: 'messenger',
    name: 'Messenger',
    icon: Facebook,
    color: 'bg-blue-500',
    textColor: 'text-blue-500',
    description: 'Facebook Messenger for Pages — send/receive messages, auto-reply',
    devPortalUrl: 'https://developers.facebook.com/apps',
    scopes: ['pages_messaging', 'pages_manage_metadata', 'pages_show_list'],
    envVars: ['FACEBOOK_CLIENT_ID', 'FACEBOOK_CLIENT_SECRET', 'MESSENGER_VERIFY_TOKEN'],
    steps: [
      {
        text: 'Messenger uses the same Meta app as Facebook. Ensure "Messenger" product is added.',
        code: 'https://developers.facebook.com/apps',
      },
      {
        text: 'In the Messenger settings, set the webhook URL to:',
        code: 'http://localhost:8083/api/v1/messenger/webhook',
      },
      {
        text: 'Set the Verify Token to match MESSENGER_VERIFY_TOKEN in your .env (default: cloudless_messenger_verify).',
      },
      {
        text: 'Subscribe to fields: messages, messaging_postbacks, message_echoes.',
      },
      {
        text: 'After connecting a Facebook Page, use the Messenger Setup endpoint to subscribe the Page and configure the greeting, Get Started button, and persistent menu.',
      },
    ],
  },
  {
    id: 'threads',
    name: 'Threads',
    icon: ThreadsIcon,
    color: 'bg-gray-900',
    textColor: 'text-gray-900 dark:text-gray-100',
    description: 'Text-based conversations by Meta',
    devPortalUrl: 'https://developers.facebook.com/apps',
    scopes: ['threads_basic', 'threads_content_publish'],
    envVars: ['THREADS_CLIENT_ID', 'THREADS_CLIENT_SECRET'],
    steps: [
      {
        text: 'Threads uses the same Meta developer platform as Instagram and Facebook.',
        code: 'https://developers.facebook.com/apps',
      },
      {
        text: 'Open your existing Meta app (or create a new one). Click "Add Product" → search for "Threads API" and click "Set Up".',
        note: 'The Threads API was made public in 2024 — you may need to accept updated terms.',
      },
      {
        text: 'Under Threads API → Quickstart → add your Threads / Instagram account as a test user.',
      },
      {
        text: 'Add this redirect URI under Threads API → Settings:',
        code: 'http://localhost:8083/api/v1/auth/oauth/threads/callback',
      },
      {
        text: 'Go to Settings → Basic. Copy App ID → THREADS_CLIENT_ID and App Secret → THREADS_CLIENT_SECRET.',
        note: 'These may be the same values as your Facebook/Instagram app if you added Threads to the same app.',
      },
      {
        text: 'Save THREADS_CLIENT_ID and THREADS_CLIENT_SECRET in the Env Manager, then restart the API.',
      },
    ],
  },
  {
    id: 'tiktok',
    name: 'TikTok',
    icon: TikTokIcon,
    color: 'bg-black',
    textColor: 'text-black dark:text-white',
    description: 'Short-form video and photo carousels',
    devPortalUrl: 'https://developers.tiktok.com/',
    scopes: ['user.info.basic', 'video.publish', 'video.upload', 'video.list'],
    envVars: ['TIKTOK_CLIENT_KEY', 'TIKTOK_CLIENT_SECRET'],
    steps: [
      {
        text: 'Go to the TikTok Developer Portal and sign in with your TikTok account.',
        code: 'https://developers.tiktok.com/',
      },
      {
        text: 'Click "Manage apps" → "Connect an app". Choose "Create a new app". Set App name (e.g. "Cloudless Social"), category "Social Networking".',
      },
      {
        text: 'Under "Add products", enable "Login Kit" and "Content Posting API".',
        note: 'Content Posting API allows publishing videos and photo carousels. Login Kit handles OAuth.',
      },
      {
        text: 'Under Login Kit → Settings, add this redirect URI:',
        code: 'https://social.cloudless.gr/api/v1/auth/oauth/tiktok/callback',
      },
      {
        text: 'Go to "App details". Copy the Client key → TIKTOK_CLIENT_KEY and Client secret → TIKTOK_CLIENT_SECRET.',
        note: 'TikTok uses "Client key" (not Client ID). Make sure to copy from the correct field.',
      },
      {
        text: 'Add your TikTok account (@cloudless_gr) as a sandbox tester under "Sandbox testers" so you can post immediately without app review.',
        note: 'Production publishing to a real audience requires submitting the app for review (typically 1–2 weeks).',
      },
      {
        text: 'Save TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET in the Env Manager, then restart the API.',
      },
      {
        text: 'For settings management (privacy, notifications, ads, accessibility), also set up a TikTok browser session.',
        note: 'Go to the Visual Browser Login page, select TikTok, log in, then click "Import to TikTok Sidecar" to inject the session cookie.',
        code: '/browser-login',
      },
    ],
  },
  {
    id: 'telegram',
    name: 'Telegram',
    icon: Send,
    color: 'bg-sky-600',
    textColor: 'text-sky-600',
    description: 'Telegram Bot API — BotFather token, webhooks, send & AI auto-reply',
    devPortalUrl: 'https://core.telegram.org/bots',
    scopes: ['bot'],
    envVars: ['TELEGRAM_WEBHOOK_BASE'],
    steps: [
      {
        text: 'Open @BotFather in Telegram and create a bot with /newbot. Copy the authentication token.',
        code: 'https://t.me/BotFather',
      },
      {
        text: 'In SocialAuto, open the Telegram page and paste the token (Connect bot), or use Manage below after adding the channel.',
        code: '/telegram',
      },
      {
        text: 'Click Setup webhook so Telegram POSTs updates to SocialAuto (requires public HTTPS, e.g. social.cloudless.gr).',
        code: 'https://social.cloudless.gr/api/v1/telegram/webhook/{account_id}',
      },
      {
        text: 'Enable AI auto-reply or create a bot persona. Users must message the bot first — bots cannot start chats.',
      },
    ],
  },
  {
    id: 'bluesky',
    name: 'Bluesky',
    icon: Cloud,
    color: 'bg-blue-500',
    textColor: 'text-blue-500',
    description: 'AT Protocol — app-password auth, no OAuth, free API',
    devPortalUrl: 'https://bsky.app',
    scopes: ['atproto'],
    envVars: [],
    steps: [
      {
        text: 'In the Bluesky app or web, go to Settings → Privacy and security → App passwords → Add App Password. Copy the xxxx-xxxx-xxxx-xxxx value (shown once).',
        code: 'https://bsky.app/settings/app-passwords',
      },
      {
        text: 'Click Connect below and paste your handle (e.g. you.bsky.social) plus the app password. SocialAuto validates it with a live session before saving.',
      },
      {
        text: 'No developer portal or OAuth app needed — Bluesky app passwords are the whole credential.',
      },
    ],
  },
]

const platformColors: Record<string, string> = {
  linkedin: 'bg-blue-600',
  twitter: 'bg-sky-500',
  instagram: 'bg-pink-500',
  facebook: 'bg-blue-700',
  threads: 'bg-gray-900',
  tiktok: 'bg-black',
  telegram: 'bg-sky-600',
  bluesky: 'bg-blue-500',
}

// ── sub-components ────────────────────────────────────────────────────────────

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false)
  const handleCopy = () => {
    navigator.clipboard.writeText(text)
    setCopied(true)
    setTimeout(() => setCopied(false), 1800)
  }
  return (
    <button
      onClick={handleCopy}
      className="ml-2 p-1 rounded hover:bg-muted transition-colors shrink-0"
      title="Copy"
    >
      {copied ? (
        <CheckCircle2 className="h-3.5 w-3.5 text-green-500" />
      ) : (
        <Copy className="h-3.5 w-3.5 text-muted-foreground" />
      )}
    </button>
  )
}

function SetupGuideCard({ platform }: { platform: PlatformSetup }) {
  const [open, setOpen] = useState(false)
  const Icon = platform.icon

  return (
    <Card className="overflow-hidden">
      <button
        className="w-full text-left"
        onClick={() => setOpen(o => !o)}
      >
        <CardHeader className="pb-3">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-3">
              <div className={`p-2 rounded-lg ${platform.color.startsWith('bg-gradient') ? '' : platform.color}`}
                style={platform.color.startsWith('bg-gradient') ? { background: 'linear-gradient(135deg,#9333ea,#ec4899)' } : undefined}
              >
                <Icon className="h-5 w-5 text-white" />
              </div>
              <div>
                <CardTitle className="text-base">{platform.name}</CardTitle>
                <CardDescription className="text-xs mt-0.5">{platform.description}</CardDescription>
              </div>
            </div>
            <div className="flex items-center gap-2">
              <div className="hidden sm:flex gap-1 flex-wrap justify-end max-w-xs">
                {platform.envVars.map(v => (
                  <code key={v} className="text-[10px] px-1.5 py-0.5 bg-muted rounded font-mono">{v}</code>
                ))}
              </div>
              {open ? (
                <ChevronDown className="h-4 w-4 text-muted-foreground" />
              ) : (
                <ChevronRight className="h-4 w-4 text-muted-foreground" />
              )}
            </div>
          </div>
        </CardHeader>
      </button>

      {open && (
        <CardContent className="pt-0 pb-5">
          <Separator className="mb-4" />
          <ol className="space-y-4">
            {platform.steps.map((step, i) => (
              <li key={i} className="flex gap-3">
                <span className="shrink-0 w-6 h-6 rounded-full bg-primary/10 text-primary text-xs font-semibold flex items-center justify-center mt-0.5">
                  {i + 1}
                </span>
                <div className="flex-1 space-y-1.5">
                  <p className="text-sm leading-relaxed">{step.text}</p>
                  {step.code && (
                    <div className="flex items-center bg-muted rounded px-3 py-1.5">
                      <code className="text-xs font-mono flex-1 break-all">{step.code}</code>
                      <CopyButton text={step.code} />
                    </div>
                  )}
                  {step.note && (
                    <p className="text-xs text-muted-foreground italic border-l-2 border-primary/30 pl-2">{step.note}</p>
                  )}
                </div>
              </li>
            ))}
          </ol>

          {platform.troubleshooting && (
            <div className="mt-4 flex gap-2 rounded border border-amber-300/60 bg-amber-50 dark:bg-amber-950/30 dark:border-amber-800/60 p-3 text-xs text-amber-800 dark:text-amber-200">
              <AlertCircle className="h-4 w-4 shrink-0 mt-0.5" />
              <p className="leading-relaxed">{platform.troubleshooting}</p>
            </div>
          )}

          <div className="mt-5 flex flex-wrap gap-2">
            <Button size="sm" variant="outline" asChild>
              <a href={platform.devPortalUrl} target="_blank" rel="noopener noreferrer">
                <ExternalLink className="mr-1.5 h-3.5 w-3.5" />
                Open {platform.name} Developer Portal
              </a>
            </Button>
            <Button size="sm" variant="outline" asChild>
              <a href="http://localhost:8080" target="_blank" rel="noopener noreferrer">
                <Settings2 className="mr-1.5 h-3.5 w-3.5" />
                Open Env Manager to save credentials
              </a>
            </Button>
          </div>
        </CardContent>
      )}
    </Card>
  )
}

// ── main page ─────────────────────────────────────────────────────────────────

export default function AccountsPage() {
  const [connectingPlatform, setConnectingPlatform] = useState<string | null>(null)
  const [activeTab, setActiveTab] = useState<'connections' | 'setup'>('connections')
  const [expandedPageProfile, setExpandedPageProfile] = useState<string | null>(null)
  const [selectedProfileAccount, setSelectedProfileAccount] = useState<SocialAccount | null>(null)
  const { data: accounts, isLoading } = useAccounts()
  const connectMutation = useConnectAccount()
  const connectBlueskyMutation = useConnectBluesky()
  const disconnectMutation = useDisconnectAccount()
  const [bskyDialogOpen, setBskyDialogOpen] = useState(false)
  const [bskyHandle, setBskyHandle] = useState('')
  const [bskyAppPassword, setBskyAppPassword] = useState('')
  const [bskyPdsUrl, setBskyPdsUrl] = useState('')
  const syncBusinessMutation = useSyncBusinessAccounts()
  const setBusinessMutation = useSetBusinessAccount()

  const connectedAccounts = accounts || []
  const { data: scheduledPosts = [] } = useScheduledPosts()

  const upcomingForPlatform = (platformId: string): Post[] => {
    const now = new Date()
    return (scheduledPosts as Post[])
      .filter(p =>
        p.scheduled_at &&
        new Date(p.scheduled_at) > now &&
        p.targets?.some((t: PostTarget) =>
          t.platform === platformId ||
          (t.social_account as SocialAccount | undefined)?.platform === platformId
        )
      )
      .sort((a, b) => new Date(a.scheduled_at!).getTime() - new Date(b.scheduled_at!).getTime())
      .slice(0, 3)
  }

  const handleConnect = async (platformId: string) => {
    // Telegram uses BotFather credentials on /telegram (not OAuth).
    if (platformId === 'telegram') {
      window.location.href = '/telegram'
      return
    }
    // Bluesky uses handle + app password — credential dialog, not OAuth.
    if (platformId === 'bluesky') {
      setBskyDialogOpen(true)
      return
    }
    // Messenger uses Facebook OAuth — redirect to Facebook connect
    const connectPlatform = platformId === 'messenger' ? 'facebook' : platformId
    setConnectingPlatform(platformId)
    try {
      const result = await connectMutation.mutateAsync({ platform: connectPlatform, teamId: 'default' })
      const authUrl = (result as { data?: { authorization_url?: string } })?.data?.authorization_url
      if (authUrl) {
        window.location.href = authUrl
      } else {
        toast.success(`${platforms.find(p => p.id === platformId)?.name} connected!`)
      }
    } catch (err: unknown) {
      const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      toast.error(
        typeof detail === 'string'
          ? formatErrorToast('Couldn’t start the sign-in flow.', err)
          : formatErrorToast('Couldn’t start the sign-in flow. Try again, or open Setup (advanced).', err)
      )
    } finally {
      setConnectingPlatform(null)
    }
  }

  const handleBlueskyConnect = async () => {
    try {
      const res = await connectBlueskyMutation.mutateAsync({
        handle: bskyHandle.trim(),
        appPassword: bskyAppPassword.trim(),
        pdsUrl: bskyPdsUrl.trim() || undefined,
      })
      const data = (res as { data?: { handle?: string; followers?: number } })?.data
      toast.success(`Bluesky connected${data?.handle ? ` as ${data.handle}` : ''}`)
      setBskyDialogOpen(false)
      setBskyHandle('')
      setBskyAppPassword('')
      setBskyPdsUrl('')
    } catch (err: unknown) {
      const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      toast.error(
        typeof detail === 'string'
          ? detail
          : formatErrorToast('Couldn’t connect Bluesky. Check the handle and app password.', err)
      )
    }
  }

  const handleDisconnect = async (accountId: string, platformName: string) => {
    if (confirm(`Disconnect ${platformName}?`)) {
      try {
        await disconnectMutation.mutateAsync(accountId)
        toast.success(`${platformName} disconnected`)
      } catch (err: unknown) {
        toast.error(formatErrorToast('Couldn’t disconnect that channel.', err))
      }
    }
  }

  const handleSyncBusiness = async (accountId: string, platformName: string) => {
    try {
      await syncBusinessMutation.mutateAsync(accountId)
      toast.success(`Synced business accounts for ${platformName}`)
    } catch (err: unknown) {
      toast.error(formatErrorToast(`Couldn’t sync business accounts for ${platformName}.`, err))
    }
  }

  const handleSetBusinessAccount = async (parentId: string, businessAccountId: string, platformName: string) => {
    try {
      await setBusinessMutation.mutateAsync({ id: parentId, businessAccountId })
      toast.success(`${platformName} business account set as publisher`)
    } catch (err: unknown) {
      toast.error(formatErrorToast(`Couldn’t set the publishing account for ${platformName}.`, err))
    }
  }

  const EXPIRY_WARN_DAYS = 7

  const getAccountStatus = (platformId: string) => {
    // Return ALL accounts for this platform (not just the first)
    // Messenger is a Facebook Page channel — check for Facebook Page accounts
    // that have Messenger set up, not a separate "messenger" platform account.
    let accounts: SocialAccount[]
    if (platformId === 'messenger') {
      // Messenger uses Facebook Page accounts with messenger_setup in meta_data
      accounts = connectedAccounts.filter(
        (a: SocialAccount) => a.platform === 'facebook' && a.is_business
      )
    } else {
      accounts = connectedAccounts.filter((a: SocialAccount) => a.platform === platformId)
    }
    if (accounts.length === 0) return { connected: false as const, expired: false, expiringSoon: false, daysLeft: null as number | null, account: null, accounts: [] as SocialAccount[] }
    // Aggregate health: if any account is expired, show expired; if any is expiring soon, show warning
    const now = new Date()
    let expired = false
    let expiringSoon = false
    let daysLeft: number | null = null
    for (const account of accounts) {
      // platform-side revocation/expiry (OAuthException 190/460 etc.) is
      // recorded in `status` — token_expires_at is the nominal issue-time
      // date and stays in the future on revoked sessions, so checking it
      // alone renders dead connections green (observed 2026-11-30: every
      // Meta row revoked yet "Connected").
      if (account.status !== 'active') { expired = true; continue }
      if (account.token_expires_at) {
        const exp = new Date(account.token_expires_at)
        if (exp < now) { expired = true }
        else {
          const dl = Math.ceil((exp.getTime() - now.getTime()) / 86400000)
          if (dl <= EXPIRY_WARN_DAYS) { expiringSoon = true; daysLeft = daysLeft === null ? dl : Math.min(daysLeft, dl) }
        }
      }
    }
    // Use the first account for backward compatibility with status.account
    return { connected: true as const, expired, expiringSoon, daysLeft, account: accounts[0] ?? null, accounts }
  }

  const healthStats = platforms.map(p => ({ platform: p, status: getAccountStatus(p.id) }))
  const expiredCount = healthStats.filter(h => h.status.expired).length
  const expiringSoonCount = healthStats.filter(h => h.status.expiringSoon).length
  const healthyCount = healthStats.filter(h => h.status.connected && !h.status.expired && !h.status.expiringSoon).length

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-start justify-between gap-4">
        <div>
          <h1 className="text-3xl font-bold tracking-tight">Channels</h1>
          <p className="text-muted-foreground mt-1">Connect where you publish. Reconnect if a token expires.</p>
        </div>
        <Button variant="outline" asChild>
          <a href="http://localhost:8080" target="_blank" rel="noopener noreferrer">
            <Settings2 className="mr-2 h-4 w-4" />
            Env Manager (advanced)
          </a>
        </Button>
      </div>

      {/* Connection health banner */}
      {activeTab === 'connections' && connectedAccounts.length > 0 && (
        <div className={`rounded-xl border p-4 ${
          expiredCount > 0 ? 'border-red-200 bg-red-50 dark:border-red-900 dark:bg-red-950/30'
          : expiringSoonCount > 0 ? 'border-amber-200 bg-amber-50 dark:border-amber-900 dark:bg-amber-950/30'
          : 'border-green-200 bg-green-50 dark:border-green-900 dark:bg-green-950/30'
        }`}>
          <div className="flex items-center gap-3 flex-wrap">
            {expiredCount > 0
              ? <ShieldX className="h-5 w-5 text-red-600 dark:text-red-400 shrink-0" />
              : expiringSoonCount > 0
                ? <ShieldAlert className="h-5 w-5 text-amber-600 dark:text-amber-400 shrink-0" />
                : <ShieldCheck className="h-5 w-5 text-green-600 dark:text-green-400 shrink-0" />
            }
            <div className="flex-1 min-w-0">
              <p className={`font-semibold text-sm ${
                expiredCount > 0 ? 'text-red-800 dark:text-red-300'
                : expiringSoonCount > 0 ? 'text-amber-800 dark:text-amber-300'
                : 'text-green-800 dark:text-green-300'
              }`}>
                {expiredCount > 0
                  ? `${expiredCount} token${expiredCount > 1 ? 's' : ''} expired — reconnect required`
                  : expiringSoonCount > 0
                    ? `${expiringSoonCount} token${expiringSoonCount > 1 ? 's' : ''} expiring within ${EXPIRY_WARN_DAYS} days`
                    : `All ${healthyCount} connection${healthyCount !== 1 ? 's' : ''} healthy`
                }
              </p>
              <p className="text-xs text-muted-foreground mt-0.5">
                {healthyCount} healthy · {expiringSoonCount} expiring soon · {expiredCount} expired
              </p>
            </div>
            {/* Platform health dots */}
            <div className="flex items-center gap-2">
              {healthStats.map(({ platform, status }) => {
                const Icon = platform.icon
                return (
                  <div key={platform.id} className="relative" title={`${platform.name}: ${status.expired ? 'expired' : status.expiringSoon ? `${status.daysLeft}d left` : status.connected ? 'active' : 'not connected'}`}>
                    <div className={`p-1.5 rounded-full ${platform.color.startsWith('bg-gradient') ? '' : platform.color} ${!status.connected ? 'opacity-20' : ''}`}
                      style={platform.color.startsWith('bg-gradient') ? { background: 'linear-gradient(135deg,#9333ea,#ec4899)', opacity: status.connected ? 1 : 0.2 } : undefined}
                    >
                      <Icon className="h-3 w-3 text-white" />
                    </div>
                    {status.expired && (
                      <span className="absolute -top-0.5 -right-0.5 h-2.5 w-2.5 rounded-full bg-red-500 border border-background" />
                    )}
                    {status.expiringSoon && !status.expired && (
                      <span className="absolute -top-0.5 -right-0.5 h-2.5 w-2.5 rounded-full bg-amber-400 border border-background" />
                    )}
                    {status.connected && !status.expired && !status.expiringSoon && (
                      <span className="absolute -top-0.5 -right-0.5 h-2.5 w-2.5 rounded-full bg-green-500 border border-background" />
                    )}
                  </div>
                )
              })}
            </div>
          </div>
        </div>
      )}

      {/* Tab toggle */}
      <div className="flex gap-2 border-b">
        <button
          className={`px-4 py-2 text-sm font-medium border-b-2 transition-colors ${activeTab === 'connections' ? 'border-primary text-primary' : 'border-transparent text-muted-foreground hover:text-foreground'}`}
          onClick={() => setActiveTab('connections')}
        >
          Connections
        </button>
        <button
          className={`px-4 py-2 text-sm font-medium border-b-2 transition-colors flex items-center gap-1.5 ${activeTab === 'setup' ? 'border-primary text-primary' : 'border-transparent text-muted-foreground hover:text-foreground'}`}
          onClick={() => setActiveTab('setup')}
        >
          <BookOpen className="h-3.5 w-3.5" />
          Setup (advanced)
        </button>
      </div>

      {/* ── CONNECTIONS TAB ── */}
      {activeTab === 'connections' && (
        <>
          <div className="grid gap-4 md:grid-cols-2 lg:grid-cols-3">
            {platforms.map((platform) => {
              const Icon = platform.icon
              const status = getAccountStatus(platform.id)
              const isConnecting = connectingPlatform === platform.id

              return (
                <Card key={platform.id} className="relative overflow-hidden">
                  <div
                    className={`absolute top-0 left-0 h-full w-1 ${platform.color.startsWith('bg-gradient') ? '' : platform.color}`}
                    style={platform.color.startsWith('bg-gradient') ? { background: 'linear-gradient(to bottom,#9333ea,#ec4899)' } : undefined}
                  />
                  <CardHeader>
                    <div className="flex items-center gap-3">
                      <div
                        className={`p-3 rounded-xl ${platform.color.startsWith('bg-gradient') ? '' : platform.color}`}
                        style={platform.color.startsWith('bg-gradient') ? { background: 'linear-gradient(135deg,#9333ea,#ec4899)' } : undefined}
                      >
                        <Icon className="h-6 w-6 text-white" />
                      </div>
                      <div className="flex-1 min-w-0">
                        <CardTitle className="text-lg truncate">{platform.name}</CardTitle>
                        <CardDescription className="text-xs">{platform.description}</CardDescription>
                      </div>
                    </div>
                  </CardHeader>
                  <CardContent className="pt-0">
                    {status.connected ? (
                      <>
                        {status.expired && (
                          <div className="mb-3 flex items-center gap-1.5 text-xs text-red-700 dark:text-red-400 bg-red-50 dark:bg-red-950/30 rounded px-2 py-1.5">
                            <ShieldX className="h-3 w-3 shrink-0" />
                            Token expired — reconnect to continue posting
                          </div>
                        )}
                        {status.expiringSoon && !status.expired && (
                          <div className="mb-3 flex items-center gap-1.5 text-xs text-amber-700 dark:text-amber-400 bg-amber-50 dark:bg-amber-950/30 rounded px-2 py-1.5">
                            <Clock className="h-3 w-3 shrink-0" />
                            Token expires in {status.daysLeft} day{status.daysLeft !== 1 ? 's' : ''} — reconnect soon
                          </div>
                        )}
                        {/* Show connected accounts separated by Business / Personal */}
                        <div className="space-y-4">
                          {(() => {
                            const businessAccts = status.accounts.filter((a: SocialAccount) => a.is_business)
                            const personalAccts = status.accounts.filter((a: SocialAccount) => !a.is_business)

                            const renderAccount = (acct: SocialAccount) => {
                              const acctExpired = acct.token_expires_at && new Date(acct.token_expires_at) < new Date()
                              const acctExpiringSoon = acct.token_expires_at && !acctExpired && Math.ceil((new Date(acct.token_expires_at).getTime() - Date.now()) / 86400000) <= EXPIRY_WARN_DAYS
                              return (
                                <div key={acct.id} className="space-y-2 text-sm border-b last:border-b-0 pb-3 last:pb-0">
                                  <div className="flex items-center justify-between">
                                    <span className="text-muted-foreground">Account</span>
                                    <span className="font-medium truncate max-w-[150px]">
                                      {acct.username || acct.display_name || 'Connected'}
                                    </span>
                                  </div>
                                  <div className="flex items-center justify-between">
                                    <span className="text-muted-foreground">Type</span>
                                    <div className="flex items-center gap-1.5">
                                      {acct.is_business && (
                                        <Badge variant="secondary" className="text-[10px]">
                                          {acct.account_type === 'organization' ? 'Business' :
                                           acct.account_type === 'page' ? 'Page' :
                                           acct.account_type === 'business' ? 'Business' :
                                           acct.account_type === 'creator' ? 'Creator' : 'Business'}
                                        </Badge>
                                      )}
                                      {!acct.is_business && (
                                        <Badge variant="outline" className="text-[10px]">Personal</Badge>
                                      )}
                                    </div>
                                  </div>
                                  <div className="flex items-center justify-between">
                                    <span className="text-muted-foreground">Status</span>
                                    <Badge variant={acctExpired ? 'destructive' : acctExpiringSoon ? 'outline' : 'success'}>
                                      {acctExpired ? 'Expired' : acctExpiringSoon ? `${Math.ceil((new Date(acct.token_expires_at!).getTime() - Date.now()) / 86400000)}d left` : 'Active'}
                                    </Badge>
                                  </div>
                                  <div className="flex gap-2">
                                    {!acct.is_business && ['facebook', 'instagram', 'linkedin'].includes(platform.id) && (
                                      <Button
                                        size="sm"
                                        variant="outline"
                                        className="flex-1"
                                        onClick={() => handleSyncBusiness(acct.id, platform.name)}
                                        disabled={syncBusinessMutation.isPending}
                                      >
                                        {syncBusinessMutation.isPending ? (
                                          <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                                        ) : (
                                          <Building2 className="mr-1.5 h-3.5 w-3.5" />
                                        )}
                                        Sync Business
                                      </Button>
                                    )}
                                    {(acctExpired || acctExpiringSoon) && (
                                      <Button
                                        size="sm"
                                        className="flex-1"
                                        onClick={() => handleConnect(platform.id)}
                                        disabled={connectingPlatform === platform.id}
                                      >
                                        {connectingPlatform === platform.id
                                          ? <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                                          : <RefreshCw className="mr-1.5 h-3.5 w-3.5" />
                                        }
                                        Reconnect
                                      </Button>
                                    )}
                                    <Button
                                      variant="outline"
                                      size="sm"
                                      className="flex-1"
                                      onClick={() => handleDisconnect(acct.id, platform.name)}
                                      disabled={disconnectMutation.isPending}
                                    >
                                      <Trash2 className="mr-1.5 h-3.5 w-3.5" />
                                      Disconnect
                                    </Button>
                                  </div>
                                  <div className="flex gap-2">
                                    <Button
                                      size="sm"
                                      variant="ghost"
                                      className="flex-1"
                                      onClick={() => setSelectedProfileAccount(acct)}
                                    >
                                      <User className="mr-1.5 h-3.5 w-3.5" />
                                      Edit Profile
                                    </Button>
                                    {platform.id === 'tiktok' && (
                                      <Button
                                        size="sm"
                                        variant="ghost"
                                        className="flex-1"
                                        asChild
                                      >
                                        <Link href="/tiktok">Manage</Link>
                                      </Button>
                                    )}
                                    {platform.id === 'telegram' && (
                                      <Button
                                        size="sm"
                                        variant="ghost"
                                        className="flex-1"
                                        asChild
                                      >
                                        <Link href="/telegram">Manage</Link>
                                      </Button>
                                    )}
                                  </div>
                                  {platform.id === 'tiktok' && (
                                    <div className="flex gap-2">
                                      <Button
                                        size="sm"
                                        variant="outline"
                                        className="flex-1"
                                        onClick={async () => {
                                          try {
                                            await accountsApi.validate(acct.id)
                                            toast.success('TikTok token is valid')
                                          } catch (err) {
                                            toast.error(formatErrorToast('TikTok token validation failed.', err))
                                          }
                                        }}
                                      >
                                        Validate
                                      </Button>
                                      <Button
                                        size="sm"
                                        variant="outline"
                                        className="flex-1"
                                        onClick={async () => {
                                          try {
                                            await accountsApi.refresh(acct.id)
                                            toast.success('TikTok token refreshed')
                                          } catch (err) {
                                            toast.error(formatErrorToast('TikTok refresh failed — reconnect.', err))
                                          }
                                        }}
                                      >
                                        Refresh token
                                      </Button>
                                    </div>
                                  )}
                                </div>
                              )
                            }

                            return (
                              <>
                                {/* Business / Page accounts */}
                                {businessAccts.length > 0 && (
                                  <div>
                                    <div className="flex items-center gap-1.5 mb-2 pb-1 border-b">
                                      <Building2 className="h-3.5 w-3.5 text-primary" />
                                      <span className="text-xs font-semibold uppercase tracking-wide text-primary">
                                        Business / Page ({businessAccts.length})
                                      </span>
                                    </div>
                                    <div className="space-y-3">
                                      {businessAccts.map(renderAccount)}
                                    </div>
                                  </div>
                                )}

                                {/* Personal accounts */}
                                {personalAccts.length > 0 && (
                                  <div>
                                    <div className="flex items-center gap-1.5 mb-2 pb-1 border-b">
                                      <User className="h-3.5 w-3.5 text-muted-foreground" />
                                      <span className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                                        Personal ({personalAccts.length})
                                      </span>
                                    </div>
                                    <div className="space-y-3">
                                      {personalAccts.map(renderAccount)}
                                    </div>
                                  </div>
                                )}
                              </>
                            )
                          })()}
                        </div>
                        {/* Always show "Add another" button so admin can connect more accounts */}
                        <div className="mt-3 flex gap-2">
                          <Button
                            variant="outline"
                            size="sm"
                            className="flex-1"
                            onClick={() => handleConnect(platform.id)}
                            disabled={isConnecting || connectMutation.isPending}
                          >
                            {isConnecting ? (
                              <Loader2 className="mr-2 h-3.5 w-3.5 animate-spin" />
                            ) : (
                              <Plus className="mr-2 h-3.5 w-3.5" />
                            )}
                            Add another {platform.name} account
                          </Button>
                        </div>

                        {/* Queue peek — upcoming scheduled posts for this platform */}
                        {(() => {
                          const upcoming = upcomingForPlatform(platform.id)
                          if (upcoming.length === 0) return null
                          return (
                            <div className="mt-4 border-t pt-3 space-y-1.5">
                              <p className="text-[10px] font-semibold uppercase tracking-wide text-muted-foreground flex items-center gap-1">
                                <Clock className="h-3 w-3" />
                                Next up ({upcoming.length})
                              </p>
                              {upcoming.map(post => (
                                <Link
                                  key={post.id}
                                  href={`/content/${post.id}/edit`}
                                  className="flex items-center gap-2 rounded px-2 py-1.5 hover:bg-muted/60 transition-colors group"
                                >
                                  <span className="text-[10px] tabular-nums text-muted-foreground w-[52px] shrink-0">
                                    {post.scheduled_at
                                      ? new Date(post.scheduled_at).toLocaleString('en-GB', { timeZone: 'Europe/Athens', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })
                                      : '—'}
                                  </span>
                                  <span className="text-xs text-foreground truncate flex-1">
                                    {post.content_text?.slice(0, 36) ?? '—'}{(post.content_text?.length ?? 0) > 36 ? '…' : ''}
                                  </span>
                                </Link>
                              ))}
                              <Link href="/calendar" className="block text-[10px] text-muted-foreground hover:text-primary transition-colors pt-1 pl-1">
                                View full calendar →
                              </Link>
                            </div>
                          )
                        })()}
                      </>
                    ) : (
                      <div className="space-y-3 py-2">
                        <p className="text-sm text-muted-foreground text-center">
                          Not connected yet
                        </p>
                        <p className="text-xs text-muted-foreground text-center">
                          Sign in with your personal or business account. After connecting, you can sync business pages.
                        </p>
                        {platform.id === 'bluesky' ? (
                          <Button
                            className="w-full"
                            onClick={() => handleConnect(platform.id)}
                            disabled={connectBlueskyMutation.isPending}
                          >
                            {connectBlueskyMutation.isPending ? (
                              <Loader2 className="mr-2 h-4 w-4 animate-spin" />
                            ) : (
                              <Plus className="mr-2 h-4 w-4" />
                            )}
                            Connect Bluesky
                          </Button>
                        ) : (
                        <div className="grid grid-cols-2 gap-2">
                          <Button
                            variant="outline"
                            className="flex-col h-auto py-2"
                            onClick={() => handleConnect(platform.id)}
                            disabled={isConnecting || connectMutation.isPending}
                          >
                            {isConnecting ? (
                              <Loader2 className="h-4 w-4 mb-1 animate-spin" />
                            ) : (
                              <User className="h-4 w-4 mb-1" />
                            )}
                            <span className="text-xs">Personal</span>
                          </Button>
                          <Button
                            className="flex-col h-auto py-2"
                            onClick={() => handleConnect(platform.id)}
                            disabled={isConnecting || connectMutation.isPending}
                          >
                            {isConnecting ? (
                              <Loader2 className="h-4 w-4 mb-1 animate-spin" />
                            ) : (
                              <Building2 className="h-4 w-4 mb-1" />
                            )}
                            <span className="text-xs">Business / Page</span>
                          </Button>
                        </div>
                        )}
                        {platform.id !== 'bluesky' && (
                        <p className="text-[10px] text-muted-foreground text-center">
                          Both use the same {platform.name} sign-in. The account type is detected after login.
                        </p>
                        )}
                      </div>
                    )}
                  </CardContent>
                </Card>
              )
            })}
          </div>

          {/* Connected accounts detail list — separated by business/personal */}
          {connectedAccounts.length > 0 && (
            <>
              {/* Business / Organization accounts */}
              {connectedAccounts.some((a: SocialAccount) => a.is_business) && (
                <Card>
                  <CardHeader>
                    <CardTitle className="flex items-center gap-2">
                      <Building2 className="h-5 w-5" />
                      Business & Page Accounts
                    </CardTitle>
                    <CardDescription>Organization, Page, and Business accounts used for publishing</CardDescription>
                  </CardHeader>
                  <CardContent>
                    {isLoading ? (
                      <div className="space-y-3">
                        {[1, 2].map(i => <Skeleton key={i} className="h-14 w-full" />)}
                      </div>
                    ) : (
                      <div className="space-y-3">
                        {connectedAccounts.filter((a: SocialAccount) => a.is_business).map((account: SocialAccount) => {
                          const platform = platforms.find(p => p.id === account.platform)
                          const Icon = platform?.icon || AlertCircle
                          const color = platformColors[account.platform] || 'bg-gray-500'
                          const isExpired = account.token_expires_at && new Date(account.token_expires_at) < new Date()
                          const isFacebookPage = account.platform === 'facebook' && account.account_type === 'page'
                          const isExpanded = expandedPageProfile === account.id

                          return (
                            <div key={account.id} className="rounded-lg border overflow-hidden">
                              <div className="flex items-center justify-between p-4">
                                <div className="flex items-center gap-4">
                                  <div className={`p-2 rounded-lg ${color}`}>
                                    <Icon className="h-5 w-5 text-white" />
                                  </div>
                                  <div>
                                    <p className="font-medium">{platform?.name || account.platform}</p>
                                    <p className="text-sm text-muted-foreground">
                                      @{account.username || account.display_name || 'Unknown'}
                                      <span className="ml-2 text-xs text-muted-foreground/70">
                                        ({account.account_type})
                                      </span>
                                    </p>
                                  </div>
                                </div>
                                <div className="flex items-center gap-3">
                                  <Badge variant={isExpired ? 'destructive' : 'success'}>
                                    {isExpired ? 'Token Expired' : 'Active'}
                                  </Badge>
                                  {isFacebookPage && (
                                    <Button
                                      variant="outline"
                                      size="sm"
                                      onClick={() => setExpandedPageProfile(isExpanded ? null : account.id)}
                                    >
                                      <Settings2 className="mr-1.5 h-3.5 w-3.5" />
                                      {isExpanded ? 'Hide' : 'Edit Page'}
                                    </Button>
                                  )}
                                  {account.parent_account_id && (
                                    <Button
                                      variant="outline"
                                      size="sm"
                                      onClick={() =>
                                        handleSetBusinessAccount(account.parent_account_id!, account.account_id, platform?.name || account.platform)
                                      }
                                      disabled={setBusinessMutation.isPending}
                                    >
                                      {setBusinessMutation.isPending ? (
                                        <Loader2 className="mr-1.5 h-3.5 w-3.5 animate-spin" />
                                      ) : (
                                        <Building2 className="mr-1.5 h-3.5 w-3.5" />
                                      )}
                                      Use for Publishing
                                    </Button>
                                  )}
                                  <Button variant="ghost" size="icon" onClick={() => handleDisconnect(account.id, platform?.name || account.platform)}>
                                    <Trash2 className="h-4 w-4 text-destructive" />
                                  </Button>
                                </div>
                              </div>
                              {isFacebookPage && isExpanded && (
                                <div className="p-4 pt-0">
                                  <PageProfileEditor
                                    accountId={account.id}
                                    accountName={account.username || account.display_name || undefined}
                                  />
                                </div>
                              )}
                            </div>
                          )
                        })}
                      </div>
                    )}
                  </CardContent>
                </Card>
              )}

              {/* Personal accounts */}
              {connectedAccounts.some((a: SocialAccount) => !a.is_business) && (
                <Card>
                  <CardHeader>
                    <CardTitle className="flex items-center gap-2">
                      <User className="h-5 w-5" />
                      Personal Accounts
                    </CardTitle>
                    <CardDescription>Personal profiles connected for cross-posting</CardDescription>
                  </CardHeader>
                  <CardContent>
                    {isLoading ? (
                      <div className="space-y-3">
                        {[1, 2].map(i => <Skeleton key={i} className="h-14 w-full" />)}
                      </div>
                    ) : (
                      <div className="space-y-3">
                        {connectedAccounts.filter((a: SocialAccount) => !a.is_business).map((account: SocialAccount) => {
                          const platform = platforms.find(p => p.id === account.platform)
                          const Icon = platform?.icon || AlertCircle
                          const color = platformColors[account.platform] || 'bg-gray-500'
                          const isExpired = account.token_expires_at && new Date(account.token_expires_at) < new Date()

                          return (
                            <div key={account.id} className="flex items-center justify-between p-4 rounded-lg border">
                              <div className="flex items-center gap-4">
                                <div className={`p-2 rounded-lg ${color}`}>
                                  <Icon className="h-5 w-5 text-white" />
                                </div>
                                <div>
                                  <p className="font-medium">{platform?.name || account.platform}</p>
                                  <p className="text-sm text-muted-foreground">@{account.username || account.display_name || 'Unknown'}</p>
                                </div>
                              </div>
                              <div className="flex items-center gap-3">
                                <Badge variant={isExpired ? 'destructive' : 'success'}>
                                  {isExpired ? 'Token Expired' : 'Active'}
                                </Badge>
                                <Button
                                  variant="outline"
                                  size="sm"
                                  onClick={() => setSelectedProfileAccount(account)}
                                >
                                  <User className="mr-1.5 h-3.5 w-3.5" />
                                  Edit Profile
                                </Button>
                                <Button variant="ghost" size="icon" onClick={() => handleDisconnect(account.id, platform?.name || account.platform)}>
                                  <Trash2 className="h-4 w-4 text-destructive" />
                                </Button>
                              </div>
                            </div>
                          )
                        })}
                      </div>
                    )}
                  </CardContent>
                </Card>
              )}
            </>
          )}

          {/* Quick link to setup if no accounts */}
          {!isLoading && connectedAccounts.length === 0 && (
            <Card className="border-dashed">
              <CardContent className="py-10 text-center">
                <CheckCircle2 className="h-10 w-10 text-muted-foreground/30 mx-auto mb-3" />
                <p className="font-medium mb-1">No channels connected yet</p>
                <p className="text-sm text-muted-foreground mb-4">
                  Connect at least one channel to publish and schedule posts.
                </p>
                <Button variant="outline" onClick={() => setActiveTab('setup')}>
                  <BookOpen className="mr-2 h-4 w-4" />
                  Open Setup (advanced)
                </Button>
              </CardContent>
            </Card>
          )}
        </>
      )}

      {/* ── SETUP GUIDE TAB ── */}
      {activeTab === 'setup' && (
        <div className="space-y-4">
          {/* How it works banner */}
          <Card className="bg-primary/5 border-primary/20">
            <CardContent className="py-4">
              <div className="flex gap-4">
                <div className="shrink-0 space-y-2 text-sm">
                  <p className="font-semibold text-primary">How credential setup works</p>
                  <ol className="space-y-1 text-muted-foreground list-decimal list-inside">
                    <li>Create a developer app on the platform's portal (see guide per platform below)</li>
                    <li>Copy the Client ID and Client Secret from the portal</li>
                    <li>
                      Open the{' '}
                      <a href="http://localhost:8080" target="_blank" rel="noopener noreferrer" className="text-primary underline font-medium">
                        Env Manager ↗
                      </a>
                      {' '}(login: <code className="font-mono text-xs bg-muted px-1 rounded">admin / admin</code>) and paste the values
                    </li>
                    <li>Click Save in the Env Manager — the backend picks up new vars automatically</li>
                    <li>Return to "Connections" and click Connect</li>
                  </ol>
                </div>
              </div>
            </CardContent>
          </Card>

          {/* Per-platform guides */}
          <div className="space-y-3">
            {platforms.map(platform => (
              <SetupGuideCard key={platform.id} platform={platform} />
            ))}
          </div>

          {/* Env Manager shortcut */}
          <Card>
            <CardContent className="py-5">
              <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
                <div>
                  <p className="font-medium">Ready to save your credentials?</p>
                  <p className="text-sm text-muted-foreground mt-0.5">
                    The Env Manager lets you set all environment variables without editing files.
                    Login with <code className="font-mono text-xs bg-muted px-1 rounded">admin / admin</code>.
                  </p>
                </div>
                <Button asChild className="shrink-0">
                  <a href="http://localhost:8080" target="_blank" rel="noopener noreferrer">
                    <Settings2 className="mr-2 h-4 w-4" />
                    Open Env Manager
                  </a>
                </Button>
              </div>
            </CardContent>
          </Card>
        </div>
      )}

      {/* Bluesky credential dialog — handle + app password (no OAuth) */}
      <Dialog open={bskyDialogOpen} onOpenChange={setBskyDialogOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Connect Bluesky</DialogTitle>
            <DialogDescription>
              Paste your handle and an app password from bsky.app → Settings → Privacy and
              security → App passwords. SocialAuto verifies it with a live session before saving.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div>
              <label className="text-sm font-medium" htmlFor="bsky-handle">Handle</label>
              <Input
                id="bsky-handle"
                placeholder="you.bsky.social"
                value={bskyHandle}
                onChange={(e) => setBskyHandle(e.target.value)}
                autoComplete="off"
              />
            </div>
            <div>
              <label className="text-sm font-medium" htmlFor="bsky-app-password">App password</label>
              <Input
                id="bsky-app-password"
                type="password"
                placeholder="xxxx-xxxx-xxxx-xxxx"
                value={bskyAppPassword}
                onChange={(e) => setBskyAppPassword(e.target.value)}
                autoComplete="off"
              />
            </div>
            <div>
              <label className="text-sm font-medium" htmlFor="bsky-pds">PDS URL (optional)</label>
              <Input
                id="bsky-pds"
                placeholder="https://bsky.social"
                value={bskyPdsUrl}
                onChange={(e) => setBskyPdsUrl(e.target.value)}
                autoComplete="off"
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setBskyDialogOpen(false)}>
              Cancel
            </Button>
            <Button
              onClick={handleBlueskyConnect}
              disabled={connectBlueskyMutation.isPending || !bskyHandle.trim() || !bskyAppPassword.trim()}
            >
              {connectBlueskyMutation.isPending ? (
                <Loader2 className="mr-2 h-4 w-4 animate-spin" />
              ) : null}
              Connect
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Profile editor overlay */}
      {selectedProfileAccount && (
        <div className="fixed inset-0 z-50 bg-black/60 flex items-start justify-center p-4 overflow-y-auto">
          <div className="mt-8 w-full max-w-2xl">
            <ProfileEditor
              account={selectedProfileAccount}
              onClose={() => setSelectedProfileAccount(null)}
            />
          </div>
        </div>
      )}
    </div>
  )
}
