import { Bot, Sparkles, Compass, Orbit, Leaf, Cat, Rocket, Gem } from "lucide-react";
import type { Profile } from "./types";

export const avatarChoices = [
  { id: "bot", label: "机器人", icon: Bot },
  { id: "sparkles", label: "星光", icon: Sparkles },
  { id: "compass", label: "指南针", icon: Compass },
  { id: "orbit", label: "星轨", icon: Orbit },
  { id: "leaf", label: "新叶", icon: Leaf },
  { id: "cat", label: "小猫", icon: Cat },
  { id: "rocket", label: "火箭", icon: Rocket },
  { id: "gem", label: "晶石", icon: Gem },
];
export function avatarFor(profile: Pick<Profile, "id" | "avatarIcon">) {
  return avatarChoices.find((a) => a.id === profile.avatarIcon) ||
    avatarChoices[(parseInt(profile.id.replaceAll("-", "").slice(0, 8), 16) || 0) % avatarChoices.length];
}
export default function ProfileAvatar({ profile }: { profile: Pick<Profile, "id" | "avatarIcon"> }) {
  const Icon = avatarFor(profile).icon;
  return <span className="chat-demo-avatar" aria-hidden="true"><Icon size={21} /></span>;
}
