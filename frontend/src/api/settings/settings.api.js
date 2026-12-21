import api from "../axios";

const settingsApi = {
  // ==========================================
  // GET CURRENT PROFILE
  // ==========================================

  async getProfile() {
    const response = await api.get("/auth/me/");

    return response.data;
  },

  // ==========================================
  // UPDATE CURRENT PROFILE
  // ==========================================

  async updateProfile(data) {
    if (data.profile_image instanceof File) {
      throw new Error("Profile image files must be uploaded directly to R2.");
    }

    const payload = Object.fromEntries(
      Object.entries(data).filter(([, value]) => value !== undefined),
    );

    const response = await api.patch(
      "/auth/me/",
      payload,
    );

    return response.data;
  },

  // ==========================================
  // CHANGE PASSWORD
  // ==========================================

  async changePassword(data) {
    const response = await api.post(
      "/auth/change-password/",
      data,
    );

    return response.data;
  },

  // ==========================================
  // LOGOUT
  // ==========================================

  async logout(refreshToken) {
    const response = await api.post(
      "/auth/logout/",
      {
        refresh: refreshToken,
      },
    );

    return response.data;
  },
};

export default settingsApi;
