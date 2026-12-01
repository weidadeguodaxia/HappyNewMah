export type Permissions = Record<
  | "createProfile"
  | "editProfile"
  | "startProfile"
  | "deleteProfile"
  | "invokeModel"
  | "bindChannels"
  | "shareMemory",
  boolean
>;
export interface User {
  id: string;
  username: string;
  displayName: string;
  role: "admin" | "user";
  status: "active" | "disabled";
  groupId: string;
}
export interface Session {
  user: User;
  csrfToken: string;
  policy: { profileLimit: number; openSessionLimit: number; permissions: Permissions };
  runtimeEnabled: boolean;
  feishuWizardEnabled?: boolean;
  modelManagementEnabled?: boolean;
}
export interface Profile {
  id: string;
  ownerId: string;
  displayName: string;
  avatarIcon: string | null;
  status: string;
  kind: "default" | "child";
  nativeName: string | null;
  workspaceRetained: boolean;
  observedAt: string | null;
  lastError: string | null;
  stateVerified: boolean;
  createdAt: string;
}
export interface ModelSelection {
  mode: "auto" | "fixed";
  providerId?: string;
  model?: string;
}
export interface ProfileConfiguration {
  modelOptions: {
    routingActive: boolean;
    selection: ModelSelection | null;
    choices: { providerId: string; providerName: string; model: string }[];
  };
  configured: boolean;
  editable: boolean;
  revision: string;
  maxTokens: number | null;
  reason: string | null;
}
export interface Operation {
  id: string;
  ownerId: string;
  profileId: string | null;
  kind: string;
  status: string;
  phase: string;
  attempts: number;
  lastError: string | null;
  createdAt: string;
  updatedAt: string;
}
export interface Runtime {
  ownerId: string;
  state: string;
  dataRetained: boolean;
  capabilities: {
    profileConfigurationVersion?: number | null;
    network?: string;
    limits?: Record<string, number>;
  };
  observedAt: string | null;
  lastError: string | null;
  stale: boolean;
}
export interface Group {
  id: string;
  name: string;
  profileLimit: number;
  openSessionLimit: number;
  permissions: Permissions;
  policyVersion: number;
  isDefault: boolean;
  memberCount: number;
}
export interface Audit {
  id: string;
  actorId: string | null;
  action: string;
  targetId: string | null;
  details: Record<string, unknown>;
  createdAt: string;
}
export type Page =
  | "codex"
  | "codexChat"
  | "operations"
  | "users"
  | "resources"
  | "sites"
  | "devices"
  | "groups"
  | "audit"
  | "codexProtocol"
  | "settings";
export interface Data {
  profiles: Profile[];
  operations: Operation[];
  runtimes: Runtime[];
  users: User[];
  groups: Group[];
  events: Audit[];
}

export type DialogState = {
  kind:
    | "reserve"
    | "initialize"
    | "reconcile"
    | "create"
    | "configure"
    | "start"
    | "stop"
    | "delete"
    | "cancel"
    | "user"
    | "group"
    | "deleteGroup"
    | "detail";
  ownerId?: string;
  profile?: Profile;
  user?: User;
  group?: Group;
};
