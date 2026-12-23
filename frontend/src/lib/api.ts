/**
 * Spec10x — API Client
 *
 * Centralized HTTP client for the backend API.
 * Automatically attaches Firebase auth tokens to requests.
 */

const API_BASE_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';
console.debug(`[ApiClient] Configured with BASE_URL: ${API_BASE_URL}`);

interface RequestOptions extends RequestInit {
  token?: string;
}

class ApiClient {
  private baseUrl: string;
  private tokenProvider: (() => Promise<string | null>) | null = null;

  constructor(baseUrl: string) {
    this.baseUrl = baseUrl;
  }

  /**
   * Register where fresh ID tokens come from (Firebase caches the token and
   * refreshes it shortly before its one-hour expiry). Callers keep passing
   * the session token they hold, which only signals "authenticated"; the
   * header always carries a current token, so nothing has to re-render or
   * refetch when the token rotates.
   */
  setTokenProvider(provider: (() => Promise<string | null>) | null) {
    this.tokenProvider = provider;
  }

  async resolveToken(token?: string | null): Promise<string | null> {
    if (!token) return null;
    if (this.tokenProvider) {
      try {
        const fresh = await this.tokenProvider();
        if (fresh) return fresh;
      } catch {
        // Fall back to the token the caller holds.
      }
    }
    return token;
  }

  private async request<T>(
    endpoint: string,
    options: RequestOptions = {}
  ): Promise<T> {
    const { token, ...fetchOptions } = options;

    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      ...(options.headers as Record<string, string>),
    };

    const authToken = await this.resolveToken(token);
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }

    const response = await fetch(`${this.baseUrl}${endpoint}`, {
      ...fetchOptions,
      headers,
    });

    if (!response.ok) {
      const error = await response.json().catch(() => ({
        detail: response.statusText,
      }));
      throw new ApiError(response.status, formatErrorDetail(error.detail));
    }

    // Handle 204 No Content
    if (response.status === 204) {
      return undefined as T;
    }

    return response.json();
  }

  private async requestText(
    endpoint: string,
    options: RequestOptions = {}
  ): Promise<string> {
    const { token, ...fetchOptions } = options;

    const headers: Record<string, string> = {
      ...(options.headers as Record<string, string>),
    };

    const authToken = await this.resolveToken(token);
    if (authToken) {
      headers['Authorization'] = `Bearer ${authToken}`;
    }

    const response = await fetch(`${this.baseUrl}${endpoint}`, {
      ...fetchOptions,
      headers,
    });

    if (!response.ok) {
      const error = await response.json().catch(() => ({
        detail: response.statusText,
      }));
      throw new ApiError(response.status, formatErrorDetail(error.detail));
    }

    return response.text();
  }

  // === Auth ===

  async verifyToken(token: string) {
    return this.request<UserResponse>('/api/auth/verify', {
      method: 'POST',
      body: JSON.stringify({ token }),
    });
  }

  async getMe(token: string) {
    return this.request<UserResponse>('/api/auth/me', { token });
  }

  async checkEmail(email: string) {
    return this.request<{ exists: boolean }>('/api/auth/check-email', {
      method: 'POST',
      body: JSON.stringify({ email }),
    });
  }

  // === Users ===

  async deleteData(token: string) {
    return this.request<void>('/api/users/me/data', {
      method: 'DELETE',
      token,
    });
  }

  async deleteAccount(token: string) {
    return this.request<void>('/api/users/me', {
      method: 'DELETE',
      token,
    });
  }

  async updateMe(token: string, data: UserUpdateRequest) {
    return this.request<UserResponse>('/api/users/me', {
      method: 'PATCH',
      body: JSON.stringify(data),
      token,
    });
  }

  // === Product Context ===

  async getProductContext(token: string) {
    return this.request<ProductContextResponse>('/api/users/me/product-context', {
      token,
    });
  }

  async updateProductContext(token: string, data: ProductContextUpdate) {
    return this.request<ProductContextResponse>('/api/users/me/product-context', {
      method: 'PUT',
      body: JSON.stringify(data),
      token,
    });
  }

  // === Interviews ===

  async getUploadUrl(token: string, data: UploadUrlRequest) {
    return this.request<UploadUrlResponse>('/api/interviews/upload-url', {
      method: 'POST',
      body: JSON.stringify(data),
      token,
    });
  }

  async createInterview(token: string, data: InterviewCreate) {
    return this.request<InterviewResponse>('/api/interviews', {
      method: 'POST',
      body: JSON.stringify(data),
      token,
    });
  }

  async listInterviews(token: string, sort = 'recent') {
    return this.request<InterviewResponse[]>(
      `/api/interviews?sort=${sort}`,
      { token }
    );
  }

  async getInterviewLibrary(token: string, filters: InterviewLibraryQuery = {}) {
    const params = new URLSearchParams();

    if (filters.q) params.set('q', filters.q);
    if (filters.sort) params.set('sort', filters.sort);
    if (filters.status) params.set('status', filters.status);
    if (filters.source) params.set('source', filters.source);

    const qs = params.toString();
    return this.request<InterviewLibraryResponse>(
      `/api/interviews/library${qs ? `?${qs}` : ''}`,
      { token }
    );
  }

  async getInterview(token: string, id: string) {
    return this.request<InterviewDetailResponse>(
      `/api/interviews/${id}`,
      { token }
    );
  }

  async updateInterview(token: string, id: string, data: InterviewUpdateRequest) {
    return this.request<InterviewResponse>(`/api/interviews/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
      token,
    });
  }

  async updateSpeaker(token: string, interviewId: string, speakerId: string, data: SpeakerUpdate) {
    return this.request<SpeakerResponse>(
      `/api/interviews/${interviewId}/speakers/${speakerId}`,
      {
        method: 'PUT',
        body: JSON.stringify(data),
        token
      }
    );
  }

  async deleteInterview(token: string, id: string) {
    return this.request<void>(`/api/interviews/${id}`, {
      method: 'DELETE',
      token,
    });
  }

  async reanalyzeInterview(token: string, id: string) {
    return this.request<InterviewResponse>(`/api/interviews/${id}/reanalyze`, {
      method: 'POST',
      token,
    });
  }

  async bulkReanalyzeInterviews(token: string, interviewIds: string[]) {
    return this.request<InterviewBulkResultResponse>('/api/interviews/bulk-reanalyze', {
      method: 'POST',
      body: JSON.stringify({ interview_ids: interviewIds }),
      token,
    });
  }

  async bulkDeleteInterviews(token: string, interviewIds: string[]) {
    return this.request<InterviewBulkResultResponse>('/api/interviews/bulk-delete', {
      method: 'POST',
      body: JSON.stringify({ interview_ids: interviewIds }),
      token,
    });
  }

  // === Themes ===

  async listThemes(token: string, sort = 'urgency') {
    return this.request<ThemeResponse[]>(
      `/api/themes?sort=${sort}`,
      { token }
    );
  }

  async getThemeExplorer(token: string, filters: ThemeExplorerQuery = {}) {
    const params = new URLSearchParams();

    if (filters.sort) params.set('sort', filters.sort);
    for (const source of filters.sources ?? []) {
      params.append('source', source);
    }
    if (filters.sentiment) params.set('sentiment', filters.sentiment);
    if (filters.date_from) params.set('date_from', filters.date_from);
    if (filters.date_to) params.set('date_to', filters.date_to);
    if (filters.selected_theme_id) {
      params.set('selected_theme_id', filters.selected_theme_id);
    }

    const qs = params.toString();
    return this.request<ThemeExplorerResponse>(
      `/api/themes/explorer${qs ? `?${qs}` : ''}`,
      { token }
    );
  }

  async getTheme(token: string, id: string) {
    return this.request<ThemeDetailResponse>(`/api/themes/${id}`, { token });
  }

  async getThemeBoard(token: string) {
    return this.request<BoardThemeCardResponse[]>('/api/themes/board', { token });
  }

  async updateTheme(token: string, id: string, data: ThemeUpdateRequest) {
    return this.request<ThemeResponse>(`/api/themes/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
      token,
    });
  }

  async renameTheme(token: string, id: string, name: string) {
    return this.updateTheme(token, id, { name });
  }

  async mergeTheme(token: string, targetThemeId: string, sourceThemeId: string) {
    return this.request<ThemeMergeResultResponse>(`/api/themes/${targetThemeId}/merge`, {
      method: 'POST',
      body: JSON.stringify({ source_theme_id: sourceThemeId }),
      token,
    });
  }

  async listThemeMergeSuggestions(token: string) {
    return this.request<ThemeMergeSuggestion[]>('/api/themes/merge-suggestions', { token });
  }

  async dismissThemeMergeSuggestion(token: string, id: string) {
    return this.request<void>(`/api/themes/merge-suggestions/${id}/dismiss`, {
      method: 'POST',
      token,
    });
  }

  async getThemeTrends(token: string) {
    return this.request<ThemeTrendsPageResponse>('/api/themes/trends', { token });
  }

  // === Specs (v0.8 Specification Engine) ===

  async listSpecs(token: string, status?: SpecStatus) {
    const qs = status ? `?status=${status}` : '';
    return this.request<SpecListItemResponse[]>(`/api/specs${qs}`, { token });
  }

  async createSpec(token: string, themeId: string) {
    return this.request<SpecDetailResponse>('/api/specs', {
      method: 'POST',
      body: JSON.stringify({ theme_id: themeId }),
      token,
    });
  }

  async getSpec(token: string, id: string) {
    return this.request<SpecDetailResponse>(`/api/specs/${id}`, { token });
  }

  async updateSpec(token: string, id: string, data: SpecUpdateRequest) {
    return this.request<SpecDetailResponse>(`/api/specs/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
      token,
    });
  }

  async generateSpecTasks(token: string, id: string) {
    return this.request<SpecDetailResponse>(`/api/specs/${id}/tasks`, {
      method: 'POST',
      token,
    });
  }

  async getSpecExport(token: string, id: string) {
    return this.requestText(`/api/specs/${id}/export`, { token });
  }

  async exportSpecTasksToGitHub(
    token: string,
    id: string,
    repo: string,
    githubToken: string,
  ) {
    // The GitHub token is request-scoped on the server: used for the export
    // calls, never persisted, logged, or echoed back (D-11-03).
    return this.request<GitHubExportResponse>(`/api/specs/${id}/tasks/github`, {
      method: 'POST',
      body: JSON.stringify({ repo, token: githubToken }),
      token,
    });
  }

  async getSpecOutcomes(token: string) {
    return this.request<SpecOutcomesPageResponse>('/api/specs/outcomes', { token });
  }

  // === Workspace & membership (v1.1 multi-user) ===

  async getWorkspace(token: string) {
    return this.request<WorkspaceResponse>('/api/workspace', { token });
  }

  async inviteWorkspaceMember(token: string, email: string) {
    return this.request<WorkspaceMemberResponse>('/api/workspace/members', {
      method: 'POST',
      body: JSON.stringify({ email }),
      token,
    });
  }

  async removeWorkspaceMember(token: string, memberId: string) {
    return this.request<void>(`/api/workspace/members/${memberId}`, {
      method: 'DELETE',
      token,
    });
  }

  async getMyWorkspaceInvites(token: string) {
    return this.request<WorkspaceInviteResponse[]>('/api/workspace/invites', { token });
  }

  async acceptWorkspaceInvite(token: string, inviteId: string) {
    return this.request<WorkspaceResponse>(`/api/workspace/invites/${inviteId}/accept`, {
      method: 'POST',
      token,
    });
  }

  async declineWorkspaceInvite(token: string, inviteId: string) {
    return this.request<void>(`/api/workspace/invites/${inviteId}/decline`, {
      method: 'POST',
      token,
    });
  }

  async switchWorkspace(token: string, workspaceId: string | null) {
    return this.request<WorkspaceResponse>('/api/workspace/switch', {
      method: 'POST',
      body: JSON.stringify({ workspace_id: workspaceId }),
      token,
    });
  }

  async regenerateSpec(token: string, id: string) {
    return this.request<SpecDetailResponse>(`/api/specs/${id}/regenerate`, {
      method: 'POST',
      token,
    });
  }

  async deleteSpec(token: string, id: string) {
    return this.request<void>(`/api/specs/${id}`, {
      method: 'DELETE',
      token,
    });
  }

  // === Saved Views ===

  async listSavedViews(token: string) {
    return this.request<SavedViewResponse[]>('/api/saved-views', { token });
  }

  async createSavedView(token: string, data: SavedViewCreateRequest) {
    return this.request<SavedViewResponse>('/api/saved-views', {
      method: 'POST',
      body: JSON.stringify(data),
      token,
    });
  }

  async deleteSavedView(token: string, id: string) {
    return this.request<void>(`/api/saved-views/${id}`, {
      method: 'DELETE',
      token,
    });
  }

  // === Collections ===

  async listCollections(token: string) {
    return this.request<CollectionResponse[]>('/api/collections', { token });
  }

  async createCollection(token: string, data: CollectionCreateRequest) {
    return this.request<CollectionResponse>('/api/collections', {
      method: 'POST',
      body: JSON.stringify(data),
      token,
    });
  }

  async getCollection(token: string, id: string) {
    return this.request<CollectionDetailResponse>(`/api/collections/${id}`, { token });
  }

  async updateCollection(token: string, id: string, data: CollectionUpdateRequest) {
    return this.request<CollectionResponse>(`/api/collections/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
      token,
    });
  }

  async deleteCollection(token: string, id: string) {
    return this.request<void>(`/api/collections/${id}`, {
      method: 'DELETE',
      token,
    });
  }

  async addCollectionInterviews(token: string, id: string, interviewIds: string[]) {
    return this.request<CollectionDetailResponse>(`/api/collections/${id}/interviews`, {
      method: 'POST',
      body: JSON.stringify({ interview_ids: interviewIds }),
      token,
    });
  }

  async removeCollectionInterview(token: string, id: string, interviewId: string) {
    return this.request<void>(`/api/collections/${id}/interviews/${interviewId}`, {
      method: 'DELETE',
      token,
    });
  }

  // === Feed ===

  async listFeed(
    token: string,
    filters: FeedFilters = {},
    page: { limit: number; offset: number }
  ) {
    const params = feedFilterParams(filters);
    params.set('limit', String(page.limit));
    params.set('offset', String(page.offset));
    return this.request<FeedSignalResponse[]>(`/api/feed?${params}`, { token });
  }

  async getFeedSummary(token: string, filters: FeedFilters = {}) {
    const qs = feedFilterParams(filters).toString();
    return this.request<FeedSummaryResponse>(`/api/feed/summary${qs ? `?${qs}` : ''}`, { token });
  }

  async getFeedSignal(token: string, id: string) {
    return this.request<FeedSignalDetailResponse>(`/api/feed/${id}`, { token });
  }

  // === Insights ===

  async createInsight(token: string, data: InsightCreate) {
    return this.request<InsightResponse>('/api/insights', {
      method: 'POST',
      body: JSON.stringify(data),
      token,
    });
  }

  async updateInsight(token: string, id: string, data: InsightUpdate) {
    return this.request<InsightResponse>(`/api/insights/${id}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
      token,
    });
  }

  async dismissInsight(token: string, id: string) {
    return this.request<void>(`/api/insights/${id}`, {
      method: 'DELETE',
      token,
    });
  }

  async flagInsight(token: string, id: string) {
    return this.request<InsightResponse>(`/api/insights/${id}/flag`, {
      method: 'POST',
      token,
    });
  }

  // === Ask (Q&A) ===

  async askQuestion(token: string, question: string, conversationId?: string) {
    return this.request<AskResponse>('/api/ask', {
      method: 'POST',
      body: JSON.stringify({
        question,
        conversation_id: conversationId || null,
      }),
      token,
    });
  }

  async getAskStarters(token: string) {
    return this.request<string[]>('/api/ask/starters', { token });
  }

  async listConversations(token: string) {
    return this.request<AskConversation[]>('/api/ask/conversations', { token });
  }

  async getConversation(token: string, id: string) {
    return this.request<AskConversationDetail>(
      `/api/ask/conversations/${id}`,
      { token }
    );
  }

  // === Export ===

  async exportInsights(token: string) {
    return this.requestText('/api/export/insights', { token });
  }

  async exportInterview(token: string, id: string) {
    return this.requestText(`/api/export/interview/${id}`, { token });
  }

  async exportFeed(token: string, filters: FeedFilters = {}) {
    const params = new URLSearchParams();

    if (filters.source) params.set('source', filters.source);
    if (filters.sentiment) params.set('sentiment', filters.sentiment);
    if (filters.date_from) params.set('date_from', filters.date_from);
    if (filters.date_to) params.set('date_to', filters.date_to);

    const qs = params.toString();
    return this.requestText(`/api/export/feed${qs ? `?${qs}` : ''}`, { token });
  }

  // === Billing ===

  async getUsage(token: string) {
    return this.request<UsageResponse>('/api/billing/usage', { token });
  }

  async getLimits(token: string) {
    return this.request<LimitsResponse>('/api/billing/limits', { token });
  }

  // === Notifications ===

  async getNotifications(token: string) {
    return this.request<NotificationResponse[]>('/api/notifications', { token });
  }

  async markNotificationRead(token: string, id: string) {
    return this.request<NotificationResponse>(`/api/notifications/${id}/read`, {
      method: 'PATCH',
      token,
    });
  }

  // === Home Dashboard ===

  async getHomeDashboard(token: string) {
    return this.request<HomeDashboardResponse>('/api/dashboard/home', { token });
  }

  // === Demo ===

  async loadSampleData(token: string) {
    return this.request<SampleDataResponse>('/api/demo/load-sample-data', {
      method: 'POST',
      token,
    });
  }
  // === Sources & Integrations ===

  async listDataSources(token: string) {
    return this.request<DataSourceResponse[]>('/api/data-sources', { token });
  }

  async listSourceConnections(token: string) {
    return this.request<SourceConnectionResponse[]>('/api/source-connections', { token });
  }

  async getSourceConnection(token: string, id: string) {
    return this.request<SourceConnectionDetailResponse>(
      `/api/source-connections/${id}`,
      { token }
    );
  }

  async createSourceConnection(token: string, data: SourceConnectionCreate) {
    return this.request<SourceConnectionResponse>('/api/source-connections', {
      method: 'POST',
      body: JSON.stringify(data),
      token,
    });
  }

  async disconnectSourceConnection(token: string, id: string) {
    return this.request<SourceConnectionResponse>(`/api/source-connections/${id}`, {
      method: 'DELETE',
      token,
    });
  }

  async listSyncRuns(token: string, connectionId: string, status?: string) {
    const qs = status ? `?status=${status}` : '';
    return this.request<SyncRunResponse[]>(
      `/api/source-connections/${connectionId}/sync-runs${qs}`,
      { token }
    );
  }

  async validateSourceConnection(token: string, connectionId: string) {
    return this.request<SourceConnectionResponse>(
      `/api/source-connections/${connectionId}/validate`,
      { method: 'POST', token }
    );
  }

  async triggerSourceConnectionBackfill(token: string, connectionId: string) {
    return this.request<SyncRunResponse>(
      `/api/source-connections/${connectionId}/backfill`,
      { method: 'POST', token }
    );
  }

  async triggerSourceConnectionSync(token: string, connectionId: string) {
    return this.request<SyncRunResponse>(
      `/api/source-connections/${connectionId}/sync`,
      { method: 'POST', token }
    );
  }

  async rotateSourceConnectionCredentials(token: string, connectionId: string, data: SourceConnectionCreate) {
    return this.request<SourceConnectionResponse>(
      `/api/source-connections/${connectionId}/credentials`,
      {
        method: 'PUT',
        body: JSON.stringify(data),
        token,
      }
    );
  }

  async reenableSourceConnection(token: string, connectionId: string) {
    return this.request<SourceConnectionResponse>(
      `/api/source-connections/${connectionId}/reenable`,
      {
        method: 'POST',
        token,
      }
    );
  }

  async validateSurveyCSV(token: string, file: File) {
    const formData = new FormData();
    formData.append('file', file);

    const response = await fetch(`${this.baseUrl}/api/survey-import/validate`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${await this.resolveToken(token)}` },
      body: formData,
    });

    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(
        body.detail ? formatErrorDetail(body.detail) : `Upload failed (${response.status})`
      );
    }

    return response.json();
  }

  async confirmSurveyImport(token: string, file: File) {
    const formData = new FormData();
    formData.append('file', file);

    const response = await fetch(`${this.baseUrl}/api/survey-import/confirm`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${await this.resolveToken(token)}` },
      body: formData,
    });

    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      const detail =
        typeof body.detail === 'string'
          ? body.detail
          : body.detail?.message || `Import failed (${response.status})`;
      throw new Error(detail);
    }

    return response.json() as Promise<SurveyImportConfirmResponse>;
  }

  async getSurveyImportHistory(token: string) {
    return this.request<SurveyImportHistoryResponse>('/api/survey-import/history', {
      token,
    });
  }

  async downloadSurveyTemplate(token: string): Promise<Blob> {
    const response = await fetch(`${this.baseUrl}/api/survey-import/template`, {
      headers: { Authorization: `Bearer ${await this.resolveToken(token)}` },
    });

    if (!response.ok) {
      throw new Error('Failed to download template');
    }

    return response.blob();
  }
}

// === Error class ===

/**
 * FastAPI's `detail` is usually a string, but request-validation errors (422)
 * send an array of `{loc, msg}` objects and some routes send an object such as
 * `{message, errors}`. Passing those straight to `Error` would surface as
 * "[object Object]" in the UI.
 */
export function formatErrorDetail(detail: unknown): string {
  if (typeof detail === 'string' && detail) return detail;
  if (Array.isArray(detail)) {
    const messages = detail
      .map(item => {
        if (typeof item === 'string') return item;
        if (item && typeof item === 'object' && 'msg' in item) {
          return String((item as { msg: unknown }).msg);
        }
        return null;
      })
      .filter((message): message is string => Boolean(message));
    if (messages.length > 0) return messages.join('; ');
  }
  if (detail && typeof detail === 'object') {
    const { message, errors } = detail as { message?: unknown; errors?: unknown };
    if (typeof message === 'string' && message) {
      if (Array.isArray(errors) && errors.length > 0) {
        return `${message}: ${errors.map(String).join('; ')}`;
      }
      return message;
    }
  }
  return 'An error occurred';
}

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
    this.name = 'ApiError';
  }
}

// === Types ===

export interface UserResponse {
  id: string;
  email: string;
  name: string;
  avatar_url?: string;
  plan: 'free' | 'pro' | 'business';
  created_at: string;
}

export interface UserUpdateRequest {
  name?: string;
  avatar_url?: string;
}

export interface ProductContextUpdate {
  description?: string;
  website_url?: string;
}

export interface ProductContextResponse {
  description?: string;
  website_url?: string;
  product_context_summary?: string;
  has_context: boolean;
}

export interface UploadUrlRequest {
  filename: string;
  content_type: string;
  file_size_bytes: number;
  file_hash?: string;
}

export interface UploadUrlResponse {
  upload_url: string;
  storage_path: string;
}

export interface InterviewCreate {
  filename: string;
  file_type: string;
  file_size_bytes: number;
  storage_path: string;
  file_hash?: string;
}

export interface InterviewResponse {
  id: string;
  filename: string;
  file_type: string;
  file_size_bytes: number;
  status: string;
  duration_seconds?: number;
  error_message?: string;
  comment?: string;
  created_at: string;
  updated_at: string;
}

export interface InterviewUpdateRequest {
  comment?: string;
}

export type InterviewLibrarySort = 'recent' | 'oldest' | 'name' | 'insights' | 'themes';
export type InterviewLibraryDisplayStatus = 'done' | 'processing' | 'error' | 'low_insight';

export interface InterviewThemeChipResponse {
  id: string;
  name: string;
}

export interface InterviewLibrarySourceResponse {
  provider: string;
  label: string;
  count: number;
}

export interface InterviewLibrarySummaryResponse {
  total_count: number;
  filtered_count: number;
  storage_bytes_used: number;
  storage_bytes_limit: number;
  plan: 'free' | 'pro' | 'business';
  has_data: boolean;
  available_sources: InterviewLibrarySourceResponse[];
}

export interface InterviewLibraryItemResponse {
  id: string;
  filename: string;
  file_type: string;
  created_at: string;
  updated_at: string;
  duration_seconds?: number | null;
  file_size_bytes: number;
  raw_status: string;
  display_status: InterviewLibraryDisplayStatus;
  error_message?: string | null;
  participant_summary?: string | null;
  source_provider: string;
  source_label: string;
  insights_count: number;
  themes_count: number;
  theme_chips: InterviewThemeChipResponse[];
}

export interface InterviewLibraryResponse {
  summary: InterviewLibrarySummaryResponse;
  items: InterviewLibraryItemResponse[];
}

export interface InterviewLibraryQuery {
  q?: string;
  sort?: InterviewLibrarySort;
  status?: InterviewLibraryDisplayStatus | null;
  source?: string | null;
}

export interface InterviewBulkFailureResponse {
  interview_id: string;
  error: string;
}

export interface InterviewBulkResultResponse {
  requested_count: number;
  success_count: number;
  failed_count: number;
  succeeded_ids: string[];
  failures: InterviewBulkFailureResponse[];
}

export interface InterviewDetailResponse extends InterviewResponse {
  transcript?: string;
  metadata_json?: Record<string, unknown>;
  speakers: SpeakerResponse[];
  insights: InsightResponse[];
}

export interface SpeakerResponse {
  id: string;
  interview_id: string;
  speaker_label: string;
  name?: string;
  role?: string;
  company?: string;
  is_interviewer: boolean;
  auto_detected: boolean;
}

export interface SpeakerUpdate {
  name?: string;
  role?: string;
  company?: string;
}

export interface ThemeResponse {
  id: string;
  name: string;
  description?: string;
  comment?: string;
  mention_count: number;
  sentiment_positive: number;
  sentiment_neutral: number;
  sentiment_negative: number;
  is_new: boolean;
  status: string;
  priority_state: ThemePriorityState;
  impact_score?: number;
  created_at: string;
}

/** Suggests merging `source` into `target`. Accept it with `mergeTheme`. */
export interface ThemeMergeSuggestion {
  id: string;
  reason: string;
  target: { id: string; name: string; mention_count: number };
  source: { id: string; name: string; mention_count: number };
  source_has_specs: boolean;
}

export type ThemePriorityState = 'default' | 'pinned' | 'monitoring';

export interface ThemeImpactBreakdownResponse {
  total: number;
  frequency: number;
  negative: number;
  recency: number;
  source_diversity: number;
}

export interface ThemeTrendResponse {
  direction: 'rising' | 'flat' | 'declining';
  recent_count: number;
  previous_count: number;
  window_days: number;
}

export interface ThemeScoreChangeResponse {
  delta: number;
  previous_total: number;
  frequency_delta: number;
  negative_delta: number;
  recency_delta: number;
  source_diversity_delta: number;
  window_days: number;
  explanation: string;
}

export interface ThemeChipResponse {
  id: string;
  name: string;
}

export interface SignalLinkResponse {
  kind: 'internal' | 'external';
  href: string;
  label: string;
}

export interface FeedSignalResponse {
  id: string;
  source_type: SourceType;
  source_label: string;
  provider: string;
  provider_label: string;
  signal_kind: string;
  signal_kind_label: string;
  occurred_at: string;
  title?: string;
  excerpt: string;
  author_or_speaker?: string;
  sentiment?: 'positive' | 'neutral' | 'negative';
  theme_chip?: ThemeChipResponse | null;
  link?: SignalLinkResponse | null;
}

export interface FeedSignalDetailResponse extends FeedSignalResponse {
  content_text?: string;
  metadata_json?: Record<string, unknown> | null;
}

export interface SourceBreakdownResponse {
  source_type: SourceType;
  label: string;
  count: number;
}

export interface SupportingEvidenceGroupResponse {
  source_type: SourceType;
  label: string;
  count: number;
  items: FeedSignalResponse[];
}

export interface ThemeDetailResponse extends ThemeResponse {
  sub_themes: { id: string; name: string }[];
  insights: InsightResponse[];
  impact_breakdown?: ThemeImpactBreakdownResponse;
  source_breakdown: SourceBreakdownResponse[];
  supporting_evidence: SupportingEvidenceGroupResponse[];
  trend?: ThemeTrendResponse | null;
  score_change?: ThemeScoreChangeResponse | null;
}

export interface BoardThemeCardResponse extends ThemeResponse {
  impact_breakdown: ThemeImpactBreakdownResponse;
  source_breakdown: SourceBreakdownResponse[];
  evidence_preview: FeedSignalResponse[];
  trend?: ThemeTrendResponse | null;
  score_change?: ThemeScoreChangeResponse | null;
}

export type ThemeExplorerSort = 'urgency' | 'frequency' | 'sentiment' | 'recency';
export type ThemeExplorerSentiment = 'negative' | 'positive' | 'neutral';

export interface ThemeExplorerSummary {
  interviews_count: number;
  signals_count: number;
  active_themes_count: number;
}

export interface ThemeExplorerSourceChip {
  source_type: SourceType;
  label: string;
  count: number;
}

export interface ThemeExplorerQuotePreview {
  id: string;
  excerpt: string;
  author_or_speaker?: string;
  source_label: string;
  occurred_at: string;
}

export interface ThemeExplorerCard {
  id: string;
  name: string;
  is_new: boolean;
  impact_score: number;
  mention_count: number;
  sentiment: {
    positive: number;
    neutral: number;
    negative: number;
  };
  source_chips: ThemeExplorerSourceChip[];
  quote_previews: ThemeExplorerQuotePreview[];
  trend?: ThemeTrendResponse | null;
}

export interface ThemeExplorerFilters {
  sort: ThemeExplorerSort;
  sources: SourceType[];
  sentiment?: ThemeExplorerSentiment | null;
  date_from?: string | null;
  date_to?: string | null;
  selected_theme_id?: string | null;
  available_source_types: SourceType[];
}

export interface ThemeExplorerResponse {
  summary: ThemeExplorerSummary;
  filters: ThemeExplorerFilters;
  default_selected_theme_id?: string | null;
  active_themes: ThemeExplorerCard[];
  previous_themes: ThemeExplorerCard[];
  empty_reason?: 'no_data' | 'no_matches' | string | null;
}

export interface ThemeExplorerQuery {
  sort?: ThemeExplorerSort;
  sources?: SourceType[];
  sentiment?: ThemeExplorerSentiment | null;
  date_from?: string | null;
  date_to?: string | null;
  selected_theme_id?: string | null;
}

export interface ThemeUpdateRequest {
  name?: string;
  priority_state?: ThemePriorityState;
  comment?: string;
}

export interface ThemeMergeRequest {
  source_theme_id: string;
}

export interface ThemeMergeResultResponse {
  target_theme: ThemeResponse;
  merged_insight_count: number;
  merged_sub_theme_count: number;
}

export interface InsightResponse {
  id: string;
  interview_id: string;
  theme_id?: string;
  category: string;
  title: string;
  quote: string;
  quote_start_index?: number;
  quote_end_index?: number;
  confidence: number;
  is_flagged: boolean;
  is_dismissed: boolean;
  is_manual: boolean;
  theme_suggestion?: string;
  sentiment?: string;
  provenance_label?: string;  // "high_confidence", "review_recommended", "likely_interviewer"
  provenance_reason?: string;
  is_interviewer_voice: boolean;
  created_at: string;
}

export interface InsightCreate {
  interview_id: string;
  category: string;
  title: string;
  quote: string;
  quote_start_index?: number;
  quote_end_index?: number;
  theme_id?: string;
}

export interface InsightUpdate {
  category?: string;
  title?: string;
  theme_id?: string;
}

// --- Ask (Q&A) ---

export interface AskResponse {
  answer: string;
  citations: AskCitation[];
  suggested_followups: string[];
  conversation_id: string;
  message_id: string;
}

export interface AskCitation {
  interview_id: string;
  filename: string;
  quote: string;
}

export interface AskConversation {
  id: string;
  title: string;
  created_at: string;
}

export interface AskConversationDetail extends AskConversation {
  messages: AskMessage[];
}

export interface AskMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  citations?: AskCitation[];
  created_at: string;
}

// --- Billing ---

export interface UsageResponse {
  month: string;
  interviews_uploaded: number;
  qa_queries_used: number;
  storage_bytes_used: number;
}

export interface LimitsResponse {
  plan: string;
  usage: {
    interviews_uploaded: number;
    qa_queries_used: number;
    storage_bytes_used: number;
  };
  limits: {
    interviews_per_month: number;
    qa_queries_per_month: number;
    storage_bytes: number;
  };
  remaining: {
    interviews: number;
    qa_queries: number;
    storage_bytes: number;
  };
}

// --- Demo ---

export interface SampleDataResponse {
  interviews_created: number;
  insights_discovered: number;
  themes_created: number;
}

// --- Notifications ---

export interface NotificationResponse {
  id: string;
  title: string;
  message: string;
  is_read: boolean;
  created_at: string;
}

// --- Home Dashboard ---

export interface HomeDashboardStatsResponse {
  interviews_total: number;
  interviews_this_week: number;
  active_themes_total: number;
  new_themes_this_week: number;
  signals_total: number;
  active_source_type_count: number;
  average_impact_score: number;
  average_impact_delta?: number | null;
}

export interface HomeDashboardPriorityResponse {
  id: string;
  name: string;
  impact_score: number;
  trend: 'up' | 'down' | 'flat' | string;
  primary_count_label: string;
  source_summary_label: string;
  priority_band: 'high' | 'med' | 'low' | string;
}

export interface HomeDashboardActivityResponse {
  kind: 'interview' | 'theme' | 'sync' | string;
  title: string;
  subtitle: string;
  occurred_at: string;
  href: string;
  tone: 'success' | 'accent' | 'warning' | 'danger' | string;
}

export interface HomeDashboardTrendResponse {
  id: string;
  name: string;
  velocity_delta?: number | null;
  sparkline_points: number[];
  href: string;
}

export interface HomeDashboardSpecPipelineResponse {
  draft: number;
  in_review: number;
  needs_changes: number;
  approved: number;
  in_dev: number;
  shipped: number;
  total: number;
}

export interface HomeDashboardResponse {
  has_data: boolean;
  stats: HomeDashboardStatsResponse;
  active_priorities: HomeDashboardPriorityResponse[];
  recent_activity: HomeDashboardActivityResponse[];
  emerging_trends: HomeDashboardTrendResponse[];
  spec_pipeline: HomeDashboardSpecPipelineResponse;
}

// --- Sources & Integrations ---

export type SourceType = 'interview' | 'support' | 'survey' | 'analytics';
export type ConnectionMethod = 'native_upload' | 'api_token' | 'csv_upload' | 'oauth';
export type SourceConnectionStatus =
  | 'configured'
  | 'validating'
  | 'connected'
  | 'syncing'
  | 'error'
  | 'disconnected';
export type SyncRunStatus = 'running' | 'succeeded' | 'failed';

export interface DataSourceResponse {
  id: string;
  source_type: SourceType;
  provider: string;
  display_name: string;
  connection_method: ConnectionMethod;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface SourceConnectionResponse {
  id: string;
  workspace_id: string;
  created_by_user_id: string;
  status: SourceConnectionStatus;
  last_synced_at?: string;
  last_error_summary?: string;
  created_at: string;
  updated_at: string;
  data_source: DataSourceResponse;
  total_records_synced: number;
}

export interface SourceConnectionDetailResponse extends SourceConnectionResponse {
  sync_runs: SyncRunResponse[];
}

export interface SourceConnectionCreate {
  data_source_id: string;
  secret_ref?: string;
  config_json?: Record<string, unknown>;
}

export interface SyncRunResponse {
  id: string;
  run_type: string;
  status: SyncRunStatus;
  started_at: string;
  finished_at?: string;
  cursor_in?: Record<string, unknown>;
  cursor_out?: Record<string, unknown>;
  records_seen: number;
  records_created: number;
  records_updated: number;
  records_unchanged: number;
  error_summary?: string;
  retry_of_run_id?: string;
}

export interface SurveyImportConfirmResponse {
  status: string;
  import_name: string;
  connection_id: string;
  sync_run_id: string;
  records_seen: number;
  records_created: number;
  records_updated: number;
  records_unchanged?: number;
}

export interface SurveyImportValidationResponse {
  valid: boolean;
  errors: string[];
  warnings: string[];
  preview_rows: Array<Record<string, string>>;
  total_rows: number;
  columns_found: string[];
}

export interface SurveyImportHistoryItem {
  id: string;
  connection_id: string;
  import_name: string;
  status: SyncRunStatus;
  started_at?: string;
  finished_at?: string;
  records_seen: number;
  records_created: number;
  records_updated: number;
  records_unchanged?: number;
  error_summary?: string;
}

export interface SurveyImportHistoryResponse {
  imports: SurveyImportHistoryItem[];
}

export interface FeedFilters {
  source?: SourceType;
  sentiment?: 'positive' | 'neutral' | 'negative';
  date_from?: string;
  date_to?: string;
}

/** Totals across every page of the feed for the same filters. */
export interface FeedSummaryResponse {
  total: number;
  by_source: Partial<Record<SourceType, number>>;
}

function feedFilterParams(filters: FeedFilters): URLSearchParams {
  const params = new URLSearchParams();
  if (filters.source) params.set('source', filters.source);
  if (filters.sentiment) params.set('sentiment', filters.sentiment);
  if (filters.date_from) params.set('date_from', filters.date_from);
  if (filters.date_to) params.set('date_to', filters.date_to);
  return params;
}

// === Saved Views ===

export interface SavedViewResponse {
  id: string;
  name: string;
  filters: FeedFilters;
  created_at: string;
}

export interface SavedViewCreateRequest {
  name: string;
  filters: FeedFilters;
}

// === Collections ===

export interface CollectionResponse {
  id: string;
  name: string;
  description?: string;
  interview_count: number;
  created_at: string;
  updated_at: string;
}

export interface CollectionDetailResponse extends CollectionResponse {
  interviews: InterviewResponse[];
}

export interface CollectionCreateRequest {
  name: string;
  description?: string;
}

export interface CollectionUpdateRequest {
  name?: string;
  description?: string;
}

// === Specs (v0.8 Specification Engine) ===

export type SpecStatus =
  | 'draft'
  | 'in_review'
  | 'needs_changes'
  | 'approved'
  | 'in_dev'
  | 'shipped';

export type SpecGenerationStatus = 'generating' | 'ready' | 'error';

export interface SpecSection {
  key: string;
  title: string;
  content: string;
  citations: number[];
}

export interface SpecEvidenceItem {
  ref: number;
  signal_id: string;
  source_type: string;
  source_label: string;
  provider_label: string;
  signal_kind: string;
  signal_kind_label: string;
  excerpt: string;
  author_or_speaker?: string | null;
  sentiment?: string | null;
  occurred_at: string;
  link?: { kind: string; href: string; label: string } | null;
}

export interface SpecTask {
  number: number;
  title: string;
  summary: string;
  complexity: 'S' | 'M' | 'L' | string;
  depends_on: number[];
  citations: number[];
  // v1.1: set once the task has been exported to GitHub Issues
  issue_url?: string | null;
  issue_number?: number | null;
}

export interface GitHubExportTaskResult {
  number: number | null;
  title: string;
  status: 'created' | 'already_exported' | 'failed' | 'not_attempted';
  issue_url: string | null;
  error: string | null;
}

export interface GitHubExportResponse {
  repo: string;
  created: number;
  results: GitHubExportTaskResult[];
  tasks: SpecTask[];
}

export interface SpecListItemResponse {
  id: string;
  title: string;
  status: SpecStatus;
  generation_status: SpecGenerationStatus;
  theme_id?: string | null;
  theme_name_snapshot: string;
  impact_score_snapshot?: number | null;
  section_count: number;
  evidence_count: number;
  task_count: number;
  is_edited: boolean;
  shipped_at?: string | null;
  created_at: string;
  updated_at: string;
}

export interface SpecDetailResponse extends SpecListItemResponse {
  generation_error?: string | null;
  model_used?: string | null;
  sections: SpecSection[];
  evidence: SpecEvidenceItem[];
  tasks: SpecTask[];
  tasks_generated_at?: string | null;
}

export interface SpecUpdateRequest {
  title?: string;
  status?: SpecStatus;
  sections?: Array<{ key: string; content: string }>;
}

// === Outcomes (v1.0 Full Loop) ===

export type SpecOutcomeState =
  | 'improving'
  | 'worsening'
  | 'flat'
  | 'too_early'
  | 'insufficient_data'
  | 'unavailable';

export interface SpecOutcomeResponse {
  spec_id: string;
  title: string;
  theme_id?: string | null;
  theme_name: string;
  shipped_at: string;
  state: SpecOutcomeState;
  pre_counts: number[];
  post_counts: number[];
  pre_weekly_avg?: number | null;
  post_weekly_avg?: number | null;
}

export interface SpecOutcomesPageResponse {
  window_weeks: number;
  specs: SpecOutcomeResponse[];
  has_data: boolean;
}

// === Trends (v0.8) ===

export interface TrendThemeResponse {
  id: string;
  name: string;
  direction: 'rising' | 'flat' | 'declining';
  recent_count: number;
  previous_count: number;
  impact_score: number;
  priority_state: string;
  weekly_counts: number[];
}

export interface ThemeTrendsPageResponse {
  window_days: number;
  weeks: string[];
  themes: TrendThemeResponse[];
  has_data: boolean;
}

// === Workspace & membership types (v1.1 multi-user) ===

export interface WorkspaceMemberResponse {
  id: string;
  name: string;
  email: string;
  role: 'owner' | 'member';
  status: 'invited' | 'active';
  is_you: boolean;
  joined_at: string | null;
}

export interface WorkspaceOptionResponse {
  id: string;
  name: string;
  owner_email: string;
  is_personal: boolean;
  is_active: boolean;
}

export interface WorkspaceResponse {
  id: string;
  name: string;
  owner_email: string;
  my_role: 'owner' | 'member';
  members: WorkspaceMemberResponse[];
  workspaces: WorkspaceOptionResponse[];
}

export interface WorkspaceInviteResponse {
  id: string;
  workspace_name: string;
  owner_name: string;
  owner_email: string;
  invited_at: string;
}

// === Singleton export ===

export const api = new ApiClient(API_BASE_URL);

