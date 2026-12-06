"use client"

import { useAuth } from "@/lib/auth";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardFooter, CardHeader, CardTitle } from "@/components/ui/card";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { AlertCircle, ArrowLeft, Check, Loader2, Tag } from "lucide-react";
import { Alert, AlertDescription } from "@/components/ui/alert";
import Link from "next/link";
import Image from "next/image";
import { Input } from "@/components/ui/input";
import { InputOTP, InputOTPGroup, InputOTPSlot } from "@/components/ui/input-otp";
import { fetchFromApi } from "@/lib/api";
import { Badge } from "@/components/ui/badge";
import TurnstileChallenge, { TURNSTILE_SITE_KEY } from "@/components/TurnstileChallenge";

const REFERRAL_STORAGE_KEY = 'op_ref';
const REFERRAL_MANUAL_FLAG_KEY = 'op_ref_via_manual';
const REFERRAL_CODE_PATTERN = /^[A-Z0-9]{4,16}$/;
const REFERRAL_REDEMPTION_WINDOW_DAYS = 30;

function LoginContent() {
	const { user, loading, error: authError, login } = useAuth();
	const [error, setError] = useState<string | null>(null);
	const router = useRouter();
	const searchParams = useSearchParams();
	const returnTo = searchParams.get('returnTo') || '/';
	const errorParam = searchParams.get('error');

	const [email, setEmail] = useState('');
	const [showOtp, setShowOtp] = useState(false);
	const [emailError, setEmailError] = useState<string | null>(null);
	const [isEmailLoading, setIsEmailLoading] = useState(false);
	const [showNameInput, setShowNameInput] = useState(false);
	const [firstName, setFirstName] = useState('');
	const [lastName, setLastName] = useState('');
	const [lastUsedProvider, setLastUsedProvider] = useState<string | null>(null);
	const [referralCode, setReferralCode] = useState('');
	const [referralOpen, setReferralOpen] = useState(false);
	const [referralApplied, setReferralApplied] = useState(false);
	const [turnstileToken, setTurnstileToken] = useState<string | null>(null);
	// Bumped after each sign-in request to remount the challenge, as its
	// token is single use.
	const [turnstileAttempt, setTurnstileAttempt] = useState(0);

	useEffect(() => {
		const storedProvider = localStorage.getItem('signin-provider');
		if (storedProvider) {
			setLastUsedProvider(storedProvider);
		}
		// Surface the existing referral if the user landed via a shared link.
		// The ReferralCapture provider writes it to localStorage on any page
		// load with ?r=<code>.
		const existing = localStorage.getItem(REFERRAL_STORAGE_KEY);
		if (existing) {
			setReferralCode(existing);
			setReferralApplied(true);
			setReferralOpen(true);
		}
	}, []);

	const applyReferralCode = () => {
		const normalized = referralCode.trim().toUpperCase();
		if (!REFERRAL_CODE_PATTERN.test(normalized)) {
			setEmailError('That referral code doesn’t look right.');
			return;
		}
		setEmailError(null);
		localStorage.setItem(REFERRAL_STORAGE_KEY, normalized);
		localStorage.setItem(REFERRAL_MANUAL_FLAG_KEY, 'true');
		setReferralCode(normalized);
		setReferralApplied(true);
	};


	// Handle error query param
	useEffect(() => {
		if (errorParam) {
			switch (errorParam) {
				case 'callback_failed':
					setError('Login failed. Please try again.');
					break;
				case 'authentication_error':
					setError('Authentication error occurred. Please try again.');
					break;
				case 'missing_code':
					setError('Authentication code missing. Please try again.');
					break;
				case 'different_provider':
					setError('This email is already associated with a different sign-in method. Please use your original sign-in method.');
					break;
				case 'login_expired':
					setError('That sign-in link took too long to complete. Please try again.');
					break;
				case 'login_cancelled':
					setError('Sign-in was cancelled. Please try again when you’re ready.');
					break;
				default:
					setError('An error occurred during login. Please try again.');
			}
		}
	}, [errorParam]);

	// If user is already logged in, redirect to return path
	useEffect(() => {
		if (user && !loading) {
			router.push(returnTo);
		}
	}, [user, loading, router, returnTo]);

	const handleLogin = async () => {
		setError(null);
		localStorage.setItem('signin-provider', 'google');
		await login();
	};

	const handleBackToStart = () => {
		setShowNameInput(false);
		setShowOtp(false);
		setEmailError(null);
	};

	const handleEmailSignIn = async (e: React.FormEvent) => {
		e.preventDefault();
		localStorage.setItem('signin-provider', 'email');
		setIsEmailLoading(true);
		setEmailError(null);
		try {
			const data = await fetchFromApi('/api/auth/email/signin', {
				method: 'POST',
				body: JSON.stringify({ email, turnstile_token: turnstileToken }),
			});
			if (data.success) {
				setError(null);
				if (data.newly_created || data.needs_name) {
					setShowNameInput(true);
				} else {
					setShowOtp(true);
				}
			} else {
				setEmailError(data.message || 'Failed to send verification code.');
			}
		} catch (error) {
			if (error instanceof Error) {
				setEmailError(error.message);
			} else {
				setEmailError('An unexpected error occurred.');
			}
		} finally {
			setIsEmailLoading(false);
			setTurnstileToken(null);
			setTurnstileAttempt((attempt) => attempt + 1);
		}
	};

	const handleNameSubmit = async (e: React.FormEvent) => {
		e.preventDefault();
		if (!firstName || !lastName) {
			setEmailError("Please enter your full name.");
			return;
		}
		setIsEmailLoading(true);
		setEmailError(null);
		try {
			const name = `${firstName} ${lastName}`;
			const data = await fetchFromApi('/api/auth/email/fullname', {
				method: 'POST',
				body: JSON.stringify({ email, name }),
			});
			if (data.success) {
				setShowNameInput(false);
				setShowOtp(true);
			} else {
				setEmailError(data.message || 'Failed to set name.');
			}
		} catch (error) {
			if (error instanceof Error) {
				setEmailError(error.message);
			} else {
				setEmailError('An unexpected error occurred.');
			}
		} finally {
			setIsEmailLoading(false);
		}
	};

	const handleVerifyCode = async (code: string) => {
		setIsEmailLoading(true);
		setEmailError(null);
		try {
			const data = await fetchFromApi('/api/auth/email/verify', {
				method: 'POST',
				body: JSON.stringify({ email, code }),
			});

			if (!data.success) {
				setEmailError(data.message || 'Failed to verify code.');
				setIsEmailLoading(false);
				return;
			}

			if (data.redirectUrl) {
				window.location.href = data.redirectUrl;
				return;
			}

			router.push(returnTo);
		} catch (error) {
			if (error instanceof Error) {
				setEmailError(error.message);
			} else {
				setEmailError('An unexpected error occurred.');
			}
		} finally {
			setIsEmailLoading(false);
		}
	};


	if (loading) {
		return (
			<div className="h-full flex flex-col items-center justify-center py-8 space-y-6">
				<Loader2 className="h-12 w-12 animate-spin text-primary" />
			</div>
		);
	}

	let headerContent = {
		title: "Sign in to Open Paper",
		description: "Connect with an account to access your papers, projects, and annotations."
	};

	if (showNameInput) {
		headerContent = {
			title: "What's your name?",
			description: "This will be displayed on your profile."
		};
	} else if (showOtp) {
		headerContent = {
			title: "Check your email",
			description: `Enter the 6-digit code we sent to ${email}. This will expire in 10 minutes.`,
		};
	}

	return (
		<div className="flex items-center justify-center h-full p-4">
			<Card className="w-full max-w-md relative">
				<CardHeader className="text-center">
					{ (showNameInput || showOtp) && (
						<Button variant="ghost" size="icon" className="absolute top-6 left-5" onClick={handleBackToStart}>
							<ArrowLeft className="h-5 w-5" />
						</Button>
					)}
					<CardTitle className="text-2xl">{headerContent.title}</CardTitle>
					<CardDescription>{headerContent.description}</CardDescription>
				</CardHeader>
				<CardContent>
					<div className="space-y-4">
						{(error || authError) && (
							<Alert variant="destructive">
								<AlertCircle className="h-4 w-4" />
								<AlertDescription>
									{error || authError}
								</AlertDescription>
							</Alert>
						)}

						{!showNameInput && !showOtp && (
							<>
								<Button
									onClick={handleLogin}
									className="w-full"
									size="lg"
								>
									<Image
										src="/logos/g_logo.webp"
										alt="Google"
										width={20}
										height={20}
										className="mr-2"
									/>
									Continue with Google
									{lastUsedProvider === 'google' && <Badge variant="secondary" className="ml-auto">Last Used</Badge>}
								</Button>

								<div className="relative my-4">
									<div className="absolute inset-0 flex items-center">
										<span className="w-full border-t" />
									</div>
									<div className="relative flex justify-center text-xs uppercase">
										<span className="bg-card px-2 text-muted-foreground">
											Or
										</span>
									</div>
								</div>
							</>
						)}

						{showOtp ? (
							<div className="space-y-4 text-center">
								<div className="flex justify-center">
									<InputOTP maxLength={6} onComplete={handleVerifyCode} disabled={isEmailLoading}>
										<InputOTPGroup>
											<InputOTPSlot index={0} />
											<InputOTPSlot index={1} />
											<InputOTPSlot index={2} />
											<InputOTPSlot index={3} />
											<InputOTPSlot index={4} />
											<InputOTPSlot index={5} />
										</InputOTPGroup>
									</InputOTP>
								</div>
								{isEmailLoading && <Loader2 className="h-6 w-6 animate-spin mx-auto" />}
							</div>
						) : showNameInput ? (
							<form onSubmit={handleNameSubmit}>
								<div className="space-y-2">
									<Input
										placeholder="First Name"
										value={firstName}
										onChange={(e) => setFirstName(e.target.value)}
										disabled={isEmailLoading}
										required
									/>
									<Input
										placeholder="Last Name"
										value={lastName}
										onChange={(e) => setLastName(e.target.value)}
										disabled={isEmailLoading}
										required
									/>
									<Button
										type="submit"
										className="w-full"
										disabled={isEmailLoading || !firstName || !lastName}
									>
										{isEmailLoading ? <Loader2 className="h-4 w-4 animate-spin" /> : "Continue"}
									</Button>
								</div>
							</form>
						) : (
							<form onSubmit={handleEmailSignIn}>
								<div className="space-y-2">
									<Input
										type="email"
										placeholder="m@example.com"
										value={email}
										onChange={(e) => setEmail(e.target.value)}
										disabled={isEmailLoading}
										required
									/>
									{TURNSTILE_SITE_KEY && (
										<TurnstileChallenge
											key={turnstileAttempt}
											siteKey={TURNSTILE_SITE_KEY}
											onToken={setTurnstileToken}
										/>
									)}
									<Button
										type="submit"
										className="w-full"
										disabled={isEmailLoading || !email || (!!TURNSTILE_SITE_KEY && !turnstileToken)}
									>
										{isEmailLoading ? <Loader2 className="h-4 w-4 animate-spin" /> : "Continue with Email"}
										{!isEmailLoading && lastUsedProvider === 'email' && <Badge variant="secondary" className="ml-auto">Last Used</Badge>}
									</Button>
								</div>
							</form>
						)}

						{emailError && (
							<Alert variant="destructive">
								<AlertCircle className="h-4 w-4" />
								<AlertDescription>
									{emailError}
								</AlertDescription>
							</Alert>
						)}
						{!showNameInput && !showOtp && (
							<div className="pt-2">
								{!referralOpen ? (
									<button
										type="button"
										className="text-xs text-muted-foreground hover:text-foreground transition-colors flex items-center gap-1"
										onClick={() => setReferralOpen(true)}
									>
										<Tag className="h-3 w-3" />
										Have a referral code?
									</button>
								) : (
									<div className="space-y-2">
										<div className="flex gap-2">
											<Input
												placeholder="ABCD123"
												value={referralCode}
												onChange={(e) => {
													setReferralCode(e.target.value.toUpperCase());
													setReferralApplied(false);
												}}
												className="font-mono text-sm tracking-widest"
												maxLength={16}
											/>
											<Button
												type="button"
												variant={referralApplied ? "secondary" : "default"}
												onClick={applyReferralCode}
												disabled={referralApplied || !referralCode}
											>
												{referralApplied ? <Check className="h-4 w-4" /> : 'Apply'}
											</Button>
										</div>
										{referralApplied && (
											<p className="text-xs text-muted-foreground">
												50% off your first month — applied at checkout. Redeem within {REFERRAL_REDEMPTION_WINDOW_DAYS} days.
											</p>
										)}
									</div>
								)}
							</div>
						)}
					</div>
				</CardContent>
				<CardFooter className="text-sm text-muted-foreground text-start">
					<div className="flex flex-wrap gap-1 justify-start">
						<span>By signing in, you agree to our</span>
						<Link href="/tos" className="text-primary hover:underline">Terms of Service</Link>
						<span>and</span>
						<Link href="/privacy" className="text-primary hover:underline">Privacy Policy</Link>
					</div>
				</CardFooter>
			</Card>
		</div>
	);
}

export default function LoginPage() {
	return (
		<Suspense fallback={
			<div className="h-full flex items-center justify-center">
				<Loader2 className="h-12 w-12 animate-spin text-primary" />
			</div>
		}>
			<LoginContent />
		</Suspense>
	)
}
