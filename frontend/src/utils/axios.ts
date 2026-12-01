import axios from 'axios';
import type { AxiosError, AxiosInstance, InternalAxiosRequestConfig } from 'axios';
import type { ApiResponse } from '@types';

// ============================================
// Axios 实例配置 - 适配后端 {success, data, error, request_id} 格式
// ============================================

const apiClient: AxiosInstance = axios.create({
  baseURL: import.meta.env.VITE_API_BASE_URL || '/api/v1',
  timeout: 30000,
  headers: {
    'Content-Type': 'application/json',
  },
});

// 请求拦截器
apiClient.interceptors.request.use(
  (config: InternalAxiosRequestConfig) => {
    // 可添加认证 token
    const token = localStorage.getItem('token');
    if (token) {
      config.headers.Authorization = `Bearer ${token}`;
    }
    
    // 生成请求 ID（如果没有）
    if (!config.headers['X-Request-ID']) {
      config.headers['X-Request-ID'] = generateRequestId();
    }
    
    return config;
  },
  (error: AxiosError) => {
    return Promise.reject(error);
  }
);

export class ApiRequestError extends Error {
  readonly status?: number;
  readonly requestId?: string;

  constructor(message: string, status?: number, requestId?: string) {
    super(message);
    this.status = status;
    this.requestId = requestId;
    this.name = 'ApiRequestError';
  }
}

async function unwrap<T>(request: Promise<{ data: ApiResponse<T> }>): Promise<T> {
  try {
    const { data } = await request;
    if (!data.success) throw new ApiRequestError(data.error || '请求失败', undefined, data.request_id);
    return data.data;
  } catch (error) {
    if (!axios.isAxiosError<ApiResponse<T>>(error)) throw error;
    if (error.response) {
      throw new ApiRequestError(error.response.data?.error || '服务器错误', error.response.status, error.response.data?.request_id);
    }
    if (error.request) throw new ApiRequestError('网络错误，请检查连接');
    throw error;
  }
}

// 生成请求 ID
function generateRequestId(): string {
  return `${Date.now()}-${Math.random().toString(36).substr(2, 9)}`;
}

// API helpers expose the business payload and reject failed envelopes.
export async function apiGet<T>(url: string, params?: Record<string, unknown>, signal?: AbortSignal): Promise<T> {
  return unwrap(apiClient.get<ApiResponse<T>>(url, { params, signal }));
}

export async function apiPost<T>(url: string, data?: Record<string, unknown>): Promise<T> {
  return unwrap(apiClient.post<ApiResponse<T>>(url, data));
}

export async function apiPut<T>(url: string, data?: Record<string, unknown>): Promise<T> {
  return unwrap(apiClient.put<ApiResponse<T>>(url, data));
}

export async function apiDelete<T>(url: string): Promise<T> {
  return unwrap(apiClient.delete<ApiResponse<T>>(url));
}

export default apiClient;
