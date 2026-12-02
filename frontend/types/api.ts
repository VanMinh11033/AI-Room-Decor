export type Role = {
  id: number;
  name: "CUSTOMER" | "ADMIN";
};

export type User = {
  id: number;
  email: string;
  full_name: string;
  is_active: boolean;
  role: Role;
  created_at: string;
  updated_at: string;
};

export type UserProfile = {
  id: number;
  phone?: string | null;
  address?: string | null;
  preferred_style?: string | null;
  preferred_colors?: string | null;
  preferred_materials?: string | null;
};

export type Category = {
  id: number;
  name: string;
  slug: string;
  description?: string | null;
  is_active: boolean;
};

export type CatalogItem = {
  id: number;
  name: string;
  slug: string;
  description?: string | null;
  is_active: boolean;
};

export type Color = {
  id: number;
  name: string;
  slug: string;
  hex_code?: string | null;
  is_active: boolean;
};

export type ProductStatus = "DRAFT" | "ACTIVE" | "INACTIVE";

export type Product = {
  id: number;
  category_id: number;
  category: Category;
  name: string;
  slug: string;
  description?: string | null;
  price: string;
  stock_quantity: number;
  style?: string | null;
  color?: string | null;
  material?: string | null;
  room_type?: string | null;
  width?: string | null;
  height?: string | null;
  depth?: string | null;
  weight?: string | null;
  tags?: string | null;
  status: ProductStatus;
  is_active: boolean;
  images: { id: number; image_url: string; alt_text?: string | null; sort_order: number; is_primary: boolean }[];
  materials: CatalogItem[];
  styles: CatalogItem[];
  room_types: CatalogItem[];
  colors: Color[];
  is_reference_ready?: boolean;
  is_composite_ready?: boolean;
};

export type Paginated<T> = {
  total: number;
  page: number;
  page_size: number;
  items: T[];
};

export type DashboardStats = {
  total_users: number;
  total_products: number;
  active_products: number;
  total_room_projects: number;
  total_design_generations: number;
  total_orders: number;
  pending_orders: number;
  completed_orders: number;
  total_ai_calls: number;
  completed_order_revenue: string;
  system_status: string;
};

export type AdminRecentOrder = {
  id: number;
  customer?: User | null;
  total_amount: string;
  status: string;
  created_at: string;
};

export type AdminRecentRoomProject = {
  id: number;
  title: string;
  customer?: User | null;
  status: string;
  room_type?: string | null;
  analysis_status?: string | null;
  design_generation_count: number;
  created_at: string;
};

export type AdminAIUsage = {
  id: number;
  user_id?: number | null;
  room_project_id?: number | null;
  provider: string;
  model: string;
  task_type: string;
  status: string;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  estimated_cost: string;
  error_code?: string | null;
  created_at: string;
};

export type AdminDashboard = {
  stats: DashboardStats;
  recent_orders: AdminRecentOrder[];
  recent_room_projects: AdminRecentRoomProject[];
  recent_ai_usage: AdminAIUsage[];
};

export type RoomProject = {
  id: number;
  user_id: number;
  title: string;
  room_type?: string | null;
  room_image_url?: string | null;
  image_original_filename?: string | null;
  image_content_type?: string | null;
  image_size_bytes?: number | null;
  status: string;
  preference_configured: boolean;
  created_at: string;
  updated_at: string;
};

export type AdminRoomProjectListItem = {
  project: RoomProject;
  customer?: User | null;
  analysis_status?: string | null;
  design_generation_count: number;
};

export type AdminRoomProjectListResponse = {
  total: number;
  items: AdminRoomProjectListItem[];
};

export type RoomAnalysis = {
  id: number;
  room_project_id: number;
  user_id: number;
  image_checksum: string;
  status: string;
  provider: string;
  model: string;
  room_type?: string | null;
  dominant_colors: { name: string; hex?: string | null; percentage?: number | null }[];
  existing_objects: { name: string; confidence: number }[];
  empty_areas: { location: string; description?: string | null; suitable_for_decor: boolean }[];
  lighting?: { type: string; level: string } | null;
  design_characteristics: string[];
  layout_summary?: string | null;
  confidence?: string | null;
  error_code?: string | null;
  error_message?: string | null;
  raw_response?: Record<string, unknown> | null;
  completed_at?: string | null;
  created_at: string;
  updated_at: string;
};

export type RoomPreference = {
  id: number;
  room_project_id: number;
  user_id: number;
  budget_min?: string | null;
  budget_max?: string | null;
  currency: string;
  purpose?: string | null;
  notes?: string | null;
  styles: CatalogItem[];
  colors: Color[];
  is_reference_ready?: boolean;
  is_composite_ready?: boolean;
  materials: CatalogItem[];
  categories: Category[];
  created_at: string;
  updated_at: string;
};

export type ProductRecommendation = {
  product: Product;
  score: number;
  reasons: string[];
  breakdown: Record<string, number>;
  role?: "ANCHOR" | "FUNCTIONAL" | "ACCENT" | string | null;
  boost?: number;
  penalty?: number;
  provenance?: Record<string, string>;
};

export type RecommendationResponse = {
  room_project_id: number;
  analysis_id: number;
  preference: RoomPreference;
  total: number;
  items: ProductRecommendation[];
  bundle?: {
    product_ids: number[];
    product_names: string[];
    total_price: number;
    total_score: number;
    remaining_budget?: number | null;
    is_budget_compliant: boolean;
    bundle_explanation: string;
    roles?: string[];
  } | null;
  effective_preference?: {
    styles: string[];
    colors: string[];
    materials: string[];
    categories: string[];
    budget_min?: number | null;
    budget_max?: number | null;
    currency: string;
    purpose?: string | null;
    notes?: string | null;
    room_type: string;
    provenance: Record<string, string>;
  } | null;
  recommendation_version?: string;
};

export type VerificationComponentScores = {
  catalog?: number | null;
  architecture?: number | null;
  proportion?: number | null;
  perspective?: number | null;
  lighting?: number | null;
  realism?: number | null;
  [key: string]: unknown;
};

export type VerificationDetails = {
  status?: string;
  component_scores?: VerificationComponentScores;
  passed?: boolean;
  warnings?: string[];
  [key: string]: unknown;
};

export type DesignGeneration = {
  id: number;
  room_project_id: number;
  user_id: number;
  status: "GENERATING" | "COMPLETED" | "FAILED" | string;
  provider: string;
  model: string;
  prompt_version: string;
  source_image_path: string;
  generated_image_url?: string | null;
  generated_image_path?: string | null;
  error_code?: string | null;
  error_message?: string | null;
  latency_ms?: number | null;
  completed_at?: string | null;
  generation_mode?: "CATALOG_ACCURATE" | "AI_PHOTOREALISTIC_PREVIEW" | string;
  is_ai_preview?: boolean;
  verification_status?: "VERIFIED" | "NEEDS_REVIEW" | "REJECTED" | "COMPOSITE_FALLBACK" | string;
  verification_details?: VerificationDetails | null;
  quality_score?: number | null;
  warnings?: string[];
  selection_mode?: "AUTO" | "MANUAL" | string | null;
  total_price?: number | null;
  products: Product[];
  created_at: string;
  updated_at: string;
};

export type DesignGenerationListResponse = {
  total: number;
  items: DesignGeneration[];
};

export type AdminRoomProjectDetail = {
  project: RoomProject;
  customer?: User | null;
  latest_analysis?: RoomAnalysis | null;
  preference?: RoomPreference | null;
  design_generations: DesignGeneration[];
};

export type AdminAIUsageSummary = {
  total_calls: number;
  success_calls: number;
  failed_calls: number;
  gemini_calls: number;
  cloudflare_calls: number;
  local_fallback_calls: number;
  composite_fallback_calls?: number;
  total_tokens: number;
  total_cost: string;
  cloud_ai_enabled?: boolean;
  today_gemini_calls?: number;
  today_cloudflare_calls?: number;
  gemini_daily_system_limit?: number;
  cloudflare_daily_system_limit?: number;
  gemini_system_quota_remaining?: number;
  cloudflare_system_quota_remaining?: number;
  cost_disclaimer?: string;
  graduation_demo_enabled?: boolean;
  graduation_demo_switch_source?: string;
  graduation_demo_daily_limit?: number;
  cloudflare_workers_paid_enabled?: boolean;
  cloudflare_effective_system_limit?: number;
  cloudflare_neuron_usage_reliable?: boolean;
  cloudflare_neuron_budget_reason?: string;
  cloudflare_neurons_estimated_daily_limit?: number;
  cloudflare_neurons_estimated_used?: number;
  cloudflare_neurons_estimated_remaining?: number;
  ai_access_mode?: "DEFENSE_ONLY" | "PUBLIC_TRIAL" | "DISABLED" | string;
  ai_access_mode_source?: string;
  ai_access_mode_updated_at?: string | null;
  ai_access_mode_updated_by_email?: string | null;
  normal_daily_user_limit?: number;
  presenter_configured?: boolean;
  image_provider?: string;
  image_model?: string;
};

export type AdminAIAccessModeStatus = {
  mode: "DEFENSE_ONLY" | "PUBLIC_TRIAL" | "DISABLED";
  source: string;
  persistent: boolean;
  message: string;
  presenter_configured: boolean;
  graduation_demo_enabled: boolean;
  graduation_demo_daily_limit: number;
  normal_daily_user_limit: number;
  cloudflare_neurons_estimated_daily_limit: number;
  cloudflare_neurons_estimated_used: number;
  cloudflare_neurons_estimated_remaining: number;
  cloudflare_system_quota_remaining: number;
  cloudflare_neuron_usage_reliable: boolean;
  cloudflare_neuron_budget_reason: string;
  cloud_ai_enabled: boolean;
  image_provider: string;
  image_model: string;
  updated_at?: string | null;
  updated_by_email?: string | null;
};

export type AdminAIUsageListResponse = {
  total: number;
  summary: AdminAIUsageSummary;
  items: AdminAIUsage[];
};

export type CartItem = {
  id: number;
  product_id: number;
  quantity: number;
  unit_price: string;
  subtotal: string;
  product: Product | null;
};

export type Cart = {
  id: number;
  items: CartItem[];
  subtotal: string;
  total_items: number;
};

export type OrderItem = {
  id: number;
  product_id: number;
  quantity: number;
  unit_price: string;
  subtotal: string;
  product: Product | null;
};

export type Order = {
  id: number;
  user_id: number;
  status: string;
  recipient_name: string;
  recipient_phone: string;
  province: string;
  ward: string;
  street_address: string;
  delivery_notes?: string | null;
  shipping_address?: string | null;
  subtotal_amount: string;
  shipping_fee?: string | null;
  shipping_fee_status: string;
  total_amount?: string | null;
  payment_method: string;
  payment_status: string;
  customer?: User | null;
  items: OrderItem[];
  created_at: string;
  updated_at: string;
};

export type ShippingPreviewResponse = {
  is_bulky: boolean;
  shipping_fee?: string | null;
  shipping_fee_status: string;
  subtotal: string;
  total_amount?: string | null;
  bulky_items: string[];
  message: string;
};

export type OrderListResponse = {
  total: number;
  items: Order[];
};

export type ProductImageCandidate = {
  id: number;
  product_id: number;
  product_name?: string | null;
  source: string;
  source_page_url?: string | null;
  image_url: string;
  public_url?: string | null;
  license?: string | null;
  license_url?: string | null;
  attribution?: string | null;
  creator?: string | null;
  status: "PENDING" | "APPROVED" | "REJECTED" | string;
  width?: number | null;
  height?: number | null;
  file_format?: string | null;
  semantic_decision?: string | null;
  created_at: string;
};

export type ProductImageCandidateList = {
  total: number;
  page: number;
  page_size: number;
  items: ProductImageCandidate[];
};

export type ProductImageCandidateSearchResult = {
  product_id: number;
  staged: number;
  skipped: number;
};
