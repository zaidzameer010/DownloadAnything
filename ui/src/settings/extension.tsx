import { Check, Copy, FolderOpen, Globe } from '@gravity-ui/icons'
import { Button, Description, Label, toast } from '@heroui/react'
import { useEffect, useState } from 'react'
import { Section, StatusLine } from '../components/settings-form'
import { errMsg } from '../fmt'
import { IconBtn } from '../icon-btn'
import {
    type BrowserInfo,
    type ExtensionSetup,
    extensionSetup,
    installExtension,
    inTauri,
    logError,
    restartBrowserWithExtension,
    revealExtension,
} from '../tauri'

export function ExtensionPane() {
    const [setup, setSetup] = useState<ExtensionSetup | null>(null)
    const [error, setError] = useState<string | null>(() =>
        inTauri() ? null : 'Open the desktop app to install the browser extension.',
    )
    const [installing, setInstalling] = useState<string | null>(null)
    const [installed, setInstalled] = useState<{
        browser: BrowserInfo
        sessionLoad: boolean
    } | null>(null)
    const [pendingRestart, setPendingRestart] = useState<BrowserInfo | null>(null)
    const [restarting, setRestarting] = useState(false)
    const [pathCopied, setPathCopied] = useState(false)

    useEffect(() => {
        if (!inTauri()) return
        extensionSetup()
            .then(setSetup)
            .catch((e) => {
                logError('extension setup', e)
                setError(errMsg(e))
            })
    }, [])

    const install = async (browser: BrowserInfo) => {
        setInstalling(browser.id)
        if (setup) {
            navigator.clipboard
                .writeText(setup.path)
                .then(() => {
                    setPathCopied(true)
                    setTimeout(() => setPathCopied(false), 1400)
                })
                .catch(() => {})
        }
        try {
            const outcome = await installExtension(browser.id)
            if (outcome.needsRestart) {
                setPendingRestart(browser)
                setInstalled(null)
            } else {
                setPendingRestart(null)
                setInstalled({ browser, sessionLoad: outcome.sessionLoad })
            }
        } catch (e) {
            logError('extension install', e)
            toast.danger('Could not open the install page', { description: errMsg(e) })
        }
        setInstalling(null)
    }

    const restart = async () => {
        if (!pendingRestart) return
        setRestarting(true)
        try {
            const outcome = await restartBrowserWithExtension(pendingRestart.id)
            setInstalled({ browser: pendingRestart, sessionLoad: outcome.sessionLoad })
            setPendingRestart(null)
        } catch (e) {
            logError('extension restart', e)
            toast.danger(`Could not restart ${pendingRestart.name}`, { description: errMsg(e) })
        }
        setRestarting(false)
    }

    const copyPath = () => {
        if (!setup) return
        navigator.clipboard.writeText(setup.path)
        setPathCopied(true)
        setTimeout(() => setPathCopied(false), 1400)
    }

    return (
        <div className="flex flex-col gap-12">
            <Section
                title="Browser extension"
                description="Send pages and media from your browser to DownloadAnything."
            >
                <div className="surface-nested density-compact flex flex-col gap-3 p-4">
                    <div className="flex items-center justify-between gap-3">
                        <span className="text-meta font-medium text-foreground-secondary">
                            Bundled extension
                        </span>
                        {setup ? (
                            <StatusLine>Ready</StatusLine>
                        ) : error ? (
                            <StatusLine tone="danger">Unavailable</StatusLine>
                        ) : (
                            <StatusLine tone="warning">Loading</StatusLine>
                        )}
                    </div>
                    {setup && (
                        <div className="flex items-center gap-2">
                            <code className="flex h-8.5 min-w-0 flex-1 items-center truncate rounded-md border border-border bg-field px-3 font-mono text-caption text-foreground-secondary">
                                {setup.path}
                            </code>
                            <IconBtn
                                size="md"
                                variant="secondary"
                                label={pathCopied ? 'Copied' : 'Copy extension path'}
                                onPress={copyPath}
                                className={pathCopied ? 'text-success' : ''}
                            >
                                {pathCopied ? (
                                    <Check width={14} height={14} />
                                ) : (
                                    <Copy width={14} height={14} />
                                )}
                            </IconBtn>
                            <IconBtn
                                size="md"
                                variant="secondary"
                                label="Show extension folder"
                                onPress={() => {
                                    revealExtension().catch((e) => {
                                        logError('extension reveal', e)
                                        toast.danger('Could not open the folder', {
                                            description: errMsg(e),
                                        })
                                    })
                                }}
                            >
                                <FolderOpen width={14} height={14} />
                            </IconBtn>
                        </div>
                    )}
                    {error && (
                        <p className="text-meta leading-relaxed text-muted" title={error}>
                            {error}
                        </p>
                    )}
                </div>

                <div className="flex flex-col gap-1.5">
                    <Label>Installed browsers</Label>
                    {setup?.browsers.length ? (
                        <div className="surface-nested density-compact flex flex-col divide-y divide-separator px-4">
                            {setup.browsers.map((browser) => (
                                <div
                                    key={browser.id}
                                    className="flex items-center justify-between gap-3 py-3"
                                >
                                    <div className="flex min-w-0 items-center gap-2.5">
                                        <Globe
                                            width={14}
                                            height={14}
                                            aria-hidden="true"
                                            className="shrink-0 text-muted"
                                        />
                                        <span className="truncate text-meta font-medium text-foreground">
                                            {browser.name}
                                        </span>
                                        {browser.running && (
                                            <span className="rounded-full border border-warning-border bg-warning-soft px-2 py-0.5 font-mono text-caption text-warning-soft-foreground">
                                                Running
                                            </span>
                                        )}
                                    </div>
                                    <Button
                                        size="sm"
                                        variant="secondary"
                                        isDisabled={!!installing}
                                        onPress={() => install(browser)}
                                    >
                                        {installing === browser.id ? 'Opening…' : 'Install'}
                                    </Button>
                                </div>
                            ))}
                        </div>
                    ) : (
                        <p className="text-meta text-muted">
                            {setup
                                ? 'No Chromium-based browsers found.'
                                : error
                                  ? 'Browser install is only available in the desktop app.'
                                  : 'Looking for browsers…'}
                        </p>
                    )}
                </div>

                {pendingRestart && (
                    <div className="surface-nested px-4 py-3.5">
                        <p className="text-meta font-semibold text-foreground">
                            {pendingRestart.name} is running
                        </p>
                        <p className="mt-1 max-w-[60ch] text-pretty text-caption leading-relaxed text-muted">
                            Restart it to load the extension. Open tabs are usually restored, but
                            unsaved work may be lost.
                        </p>
                        <div className="mt-3 flex items-center gap-2">
                            <Button
                                size="sm"
                                variant="primary"
                                isDisabled={restarting}
                                onPress={restart}
                            >
                                {restarting ? 'Restarting…' : `Restart ${pendingRestart.name}`}
                            </Button>
                            <Button
                                size="sm"
                                variant="secondary"
                                isDisabled={restarting}
                                onPress={() => setPendingRestart(null)}
                            >
                                Cancel
                            </Button>
                        </div>
                    </div>
                )}

                {installed && (
                    <div className="surface-nested px-4 py-3.5">
                        <p className="text-meta font-semibold text-foreground">
                            {installed.sessionLoad
                                ? `Opened in ${installed.browser.name}`
                                : `Finish in ${installed.browser.name}`}
                        </p>
                        <ol className="mt-2 list-decimal space-y-1 ps-4 text-meta leading-relaxed text-muted">
                            <li>Turn on Developer mode.</li>
                            <li>Click Load unpacked.</li>
                            <li>
                                Select the extension folder shown above (its path is on your
                                clipboard).
                            </li>
                        </ol>
                        <p className="mt-2 max-w-[64ch] text-pretty text-caption leading-relaxed text-muted">
                            {installed.sessionLoad
                                ? `The app passed the extension to ${installed.browser.name} for this session. If the browser was already running, it ignored it — quit and try again. Complete the steps above to keep the extension after restarting.`
                                : 'Chrome blocks silent installs of unpacked extensions, so this final selection has to happen in the browser. The folder is already open in your file manager.'}
                        </p>
                    </div>
                )}

                <Description>
                    Works with Chrome, Chrome Beta, Chrome Canary, Chromium, Brave, Edge, Vivaldi,
                    and Opera. After loading, open the extension's options and paste the token from
                    Engine &amp; RPC.
                </Description>
            </Section>
        </div>
    )
}
