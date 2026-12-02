import { useState, useEffect, useCallback } from 'react';
import { fetchFromApi } from '@/lib/api';
import { SubscriptionData, UseSubscriptionReturn } from '@/lib/schema';

export const useSubscription = (): UseSubscriptionReturn => {
    const [subscription, setSubscription] = useState<SubscriptionData | null>(null);
    const [loading, setLoading] = useState<boolean>(true);
    const [error, setError] = useState<string | null>(null);

    const fetchSubscription = useCallback(async () => {
        try {
            setLoading(true);
            setError(null);
            const response = await fetchFromApi("/api/subscription/usage");
            setSubscription(response);
        } catch (err) {
            console.error("Error fetching subscription:", err);
            setError(err instanceof Error ? err.message : "Failed to fetch subscription data");
        } finally {
            setLoading(false);
        }
    }, []);

    useEffect(() => {
        fetchSubscription();
    }, [fetchSubscription]);

    return {
        subscription,
        loading,
        error,
        refetch: fetchSubscription
    };
};

// Helper functions for common subscription checks
export const PLAN_LABELS: Record<SubscriptionData['plan'], string> = {
    basic: 'Basic',
    researcher: 'Researcher',
    team: 'Team',
};

const NEXT_PLAN: Partial<Record<SubscriptionData['plan'], SubscriptionData['plan']>> = {
    basic: 'researcher',
    researcher: 'team',
};

export const isPaidPlan = (plan: SubscriptionData['plan'] | null | undefined): boolean => {
    return !!plan && plan !== 'basic';
};

export const getStorageUsagePercentage = (subscription: SubscriptionData | null): number => {
    if (!subscription) return 0;
    const total = subscription.limits.knowledge_base_size;
    if (total === 0) return 0;
    return (subscription.usage.knowledge_base_size / total) * 100;
};

export const isStorageNearLimit = (subscription: SubscriptionData | null, threshold: number = 75): boolean => {
    return getStorageUsagePercentage(subscription) >= threshold;
};

export const isStorageAtLimit = (subscription: SubscriptionData | null): boolean => {
    return getStorageUsagePercentage(subscription) >= 100;
};

export const getPaperUploadPercentage = (subscription: SubscriptionData | null): number => {
    if (!subscription) return 0;
    const total = subscription.limits.paper_uploads;
    if (total === 0) return 0;
    return (subscription.usage.paper_uploads / total) * 100;
};

export const isPaperUploadNearLimit = (subscription: SubscriptionData | null, threshold: number = 75): boolean => {
    return getPaperUploadPercentage(subscription) >= threshold;
};

export const isPaperUploadAtLimit = (subscription: SubscriptionData | null): boolean => {
    return getPaperUploadPercentage(subscription) >= 100;
};

export const libraryPaperLimitMessage = (subscription: SubscriptionData | null): string => {
    const nextPlan = subscription ? NEXT_PLAN[subscription.plan] : undefined;
    const upgrade = nextPlan ? `, or upgrade to ${PLAN_LABELS[nextPlan]} for higher limits` : '';
    return `You've reached your paper upload limit. Delete papers from your Library${upgrade}.`;
};

export const STORAGE_LIMIT_MESSAGE = "You've reached your storage limit. Delete papers from your Library, or upgrade your plan.";

export const formatFileSize = (sizeInKb: number): string => {
    if (sizeInKb < 1024) {
        return `${sizeInKb.toFixed(1)} KB`;
    } else if (sizeInKb < 1024 * 1024) {
        return `${(sizeInKb / 1024).toFixed(1)} MB`;
    } else {
        return `${(sizeInKb / (1024 * 1024)).toFixed(1)} GB`;
    }
};

// Chat credit helper functions
export const getChatCreditUsagePercentage = (subscription: SubscriptionData | null): number => {
    if (!subscription) return 0;
    const total = subscription.limits.chat_credits_weekly;
    if (total === 0) return 0;
    return (subscription.usage.chat_credits_used / total) * 100;
};

export const isChatCreditNearLimit = (subscription: SubscriptionData | null, threshold: number = 75): boolean => {
    return getChatCreditUsagePercentage(subscription) >= threshold;
};

export const isChatCreditAtLimit = (subscription: SubscriptionData | null): boolean => {
    return getChatCreditUsagePercentage(subscription) >= 100;
};

// Audio overview credit helper functions
export const getAudioOverviewUsagePercentage = (subscription: SubscriptionData | null): number => {
    if (!subscription) return 0;
    const total = subscription.limits.audio_overviews_weekly;
    if (total === 0) return 0;
    return (subscription.usage.audio_overviews_used / total) * 100;
};

export const isAudioOverviewNearLimit = (subscription: SubscriptionData | null, threshold: number = 75): boolean => {
    return getAudioOverviewUsagePercentage(subscription) >= threshold;
};

export const isAudioOverviewAtLimit = (subscription: SubscriptionData | null): boolean => {
    return getAudioOverviewUsagePercentage(subscription) >= 100;
};

// Project usage helper functions
export const getProjectUsagePercentage = (subscription: SubscriptionData | null): number => {
    if (!subscription) return 0;
    const total = subscription.limits.projects;
    if (total === 0) return 0;
    return (subscription.usage.projects / total) * 100;
};

export const isProjectNearLimit = (subscription: SubscriptionData | null, threshold: number = 75): boolean => {
    return getProjectUsagePercentage(subscription) >= threshold;
};

export const isProjectAtLimit = (subscription: SubscriptionData | null): boolean => {
    return getProjectUsagePercentage(subscription) >= 100;
};

export const getProjectPaperHardLimit = (subscription: SubscriptionData | null): number | null => {
    return subscription?.limits.project_papers ?? null;
};

export const getProjectPaperUsagePercentage = (subscription: SubscriptionData | null, paperCount: number): number => {
    if (!subscription) return 0;
    const total = subscription.limits.project_papers;
    if (total === 0) return 0;
    return (paperCount / total) * 100;
};

export const isProjectPaperNearLimit = (subscription: SubscriptionData | null, paperCount: number, threshold: number = 75): boolean => {
    return getProjectPaperUsagePercentage(subscription, paperCount) >= threshold;
};

export const isProjectPaperAtLimit = (subscription: SubscriptionData | null, paperCount: number): boolean => {
    return getProjectPaperUsagePercentage(subscription, paperCount) >= 100;
};

// Data table usage helper functions
export const getDataTableUsagePercentage = (subscription: SubscriptionData | null): number => {
    if (!subscription) return 0;
    const total = subscription.limits.data_tables_weekly;
    if (total === 0) return 0;
    return (subscription.usage.data_tables_used / total) * 100;
};

export const isDataTableNearLimit = (subscription: SubscriptionData | null, threshold: number = 75): boolean => {
    return getDataTableUsagePercentage(subscription) >= threshold;
};

export const isDataTableAtLimit = (subscription: SubscriptionData | null): boolean => {
    return getDataTableUsagePercentage(subscription) >= 100;
};

// Discover search usage helper functions
export const getDiscoverSearchUsagePercentage = (subscription: SubscriptionData | null): number => {
    if (!subscription) return 0;
    const total = subscription.limits.discover_searches_weekly;
    if (total === 0) return 0;
    return (subscription.usage.discover_searches_used / total) * 100;
};

export const isDiscoverSearchNearLimit = (subscription: SubscriptionData | null, threshold: number = 75): boolean => {
    return getDiscoverSearchUsagePercentage(subscription) >= threshold;
};

export const isDiscoverSearchAtLimit = (subscription: SubscriptionData | null): boolean => {
    if (!subscription) return false;
    return subscription.usage.discover_searches_remaining <= 0;
};

// Calculate next Monday at 12 AM UTC for credit reset
export const nextMonday = (() => {
    const now = new Date();
    const currentDayUTC = now.getUTCDay(); // 0 = Sunday, 1 = Monday, ..., 6 = Saturday
    const daysUntilMonday = currentDayUTC === 0 ? 1 : (8 - currentDayUTC) % 7; // Days until next Monday
    const nextMondayUTC = new Date(now.getTime() + daysUntilMonday * 24 * 60 * 60 * 1000);

    // Set to start of day in UTC (00:00:00 UTC)
    nextMondayUTC.setUTCHours(0, 0, 0, 0);

    return nextMondayUTC;
})();
