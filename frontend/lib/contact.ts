export interface OfficialContactConfig {
  hotlineMasked: string;
  hotlineLabel: string;
  email: string;
  emailLabel: string;
  emailHref: string;
  zaloGroupName: string;
  zaloGroupActionLabel: string;
  zaloGroupUrl: string | null;
  zaloPrivacyNotice: string;
}

export const OFFICIAL_CONTACT: OfficialContactConfig = {
  hotlineMasked: "08986764xx",
  hotlineLabel: "Hotline: 08986764xx",
  email: "depb31052@gmail.com",
  emailLabel: "Gửi email tư vấn",
  emailHref: "mailto:depb31052@gmail.com",
  zaloGroupName: "Tư Vấn DecorPhong",
  zaloGroupActionLabel: "Tham gia nhóm Zalo tư vấn",
  zaloGroupUrl: "https://zalo.me/g/kmagfs1xmzfh5qhptgpb",
  zaloPrivacyNotice:
    "Tin nhắn trong nhóm có thể được các thành viên khác nhìn thấy. Vui lòng không chia sẻ thông tin cá nhân nhạy cảm.",
};
