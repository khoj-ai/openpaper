"use client"

import Script from "next/script";
import { useEffect, useRef, useState } from "react";

interface TurnstileOptions {
	sitekey: string;
	size: "flexible";
	callback: (token: string) => void;
	"expired-callback": () => void;
	"error-callback": () => void;
}

declare global {
	interface Window {
		turnstile?: {
			render: (container: HTMLElement, options: TurnstileOptions) => string;
			remove: (widgetId: string) => void;
		};
	}
}

/** Cloudflare Turnstile is on when its site key is configured. */
export const TURNSTILE_SITE_KEY = process.env.NEXT_PUBLIC_TURNSTILE_SITE_KEY;

interface TurnstileChallengeProps {
	siteKey: string;
	/** A token once the challenge is solved, null once it lapses. Must be stable. */
	onToken: (token: string | null) => void;
}

/** A Turnstile widget. Tokens are single use: remount it, with a new `key`,
 * for a fresh one. */
export default function TurnstileChallenge({ siteKey, onToken }: TurnstileChallengeProps) {
	const container = useRef<HTMLDivElement>(null);
	const [loaded, setLoaded] = useState(false);

	useEffect(() => {
		if (!loaded || !container.current || !window.turnstile) return;
		const widgetId = window.turnstile.render(container.current, {
			sitekey: siteKey,
			size: "flexible",
			callback: onToken,
			"expired-callback": () => onToken(null),
			"error-callback": () => onToken(null),
		});
		return () => window.turnstile?.remove(widgetId);
	}, [loaded, siteKey, onToken]);

	return (
		<>
			<Script
				src="https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit"
				onReady={() => setLoaded(true)}
			/>
			<div ref={container} />
		</>
	);
}
