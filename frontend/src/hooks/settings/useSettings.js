import { useCallback, useEffect, useRef, useState } from "react";

import settingsService from "../../services/settings.service";
import profileImageUploadService, {
  isInvalidProfileUpload,
  profileErrorMessage,
  safeHttpStatus,
} from "../../services/profileImageUpload.service";
import toast from "react-hot-toast";
import { useAuthContext } from "../../context/AuthContext";

export default function useSettings() {
  const { setUser } = useAuthContext();
  // ==========================================
  // PROFILE
  // ==========================================

  const [profile, setProfile] = useState(null);

  // ==========================================
  // PROFILE LOADING
  // ==========================================

  const [profileLoading, setProfileLoading] = useState(true);

  // ==========================================
  // PROFILE ERROR
  // ==========================================

  const [profileError, setProfileError] = useState(null);

  // ==========================================
  // PROFILE UPDATE
  // ==========================================

  const [profileUpdating, setProfileUpdating] = useState(false);

  const [profileUpdateError, setProfileUpdateError] = useState(null);

  const [profileUploadProgress, setProfileUploadProgress] = useState(0);

  const [profileUploadStage, setProfileUploadStage] = useState("");

  const pendingProfileUploadRef = useRef(null);

  // ==========================================
  // PASSWORD CHANGE
  // ==========================================

  const [passwordChanging, setPasswordChanging] = useState(false);

  const [passwordError, setPasswordError] = useState(null);

  // ==========================================
  // FETCH PROFILE
  // ==========================================

  const fetchProfile = useCallback(async () => {
    setProfileLoading(true);
    setProfileError(null);

    try {
      const data = await settingsService.getProfile();

      setProfile(data);
    } catch (error) {
      console.warn("Profile fetch failed", { status: safeHttpStatus(error) });

      setProfile(null);

      setProfileError(
        error?.response?.data?.message ||
          error?.response?.data?.detail ||
          error?.message ||
          "Unable to load profile.",
      );
    } finally {
      setProfileLoading(false);
    }
  }, []);

  // ==========================================
  // INITIAL LOAD
  // ==========================================

  useEffect(() => {
    let active = true;
    queueMicrotask(() => {
      if (active) fetchProfile();
    });
    return () => { active = false; };
  }, [fetchProfile]);

  // ==========================================
  // UPDATE PROFILE
  // ==========================================

  const updateProfile = useCallback(async (data) => {
    setProfileUpdating(true);
    setProfileUpdateError(null);
    setProfileUploadProgress(0);
    setProfileUploadStage("");

    let stage = "PROFILE_UPDATE";
    try {
      const payload = { ...data };
      const profileImage = payload.profile_image;
      delete payload.profile_image;

      if (profileImage instanceof File) {
        stage = "IMAGE_UPLOAD";
        const verifiedUpload = await profileImageUploadService.uploadToR2(
          profileImage,
          {
            pendingSession: pendingProfileUploadRef.current,
            onSessionChange: (session) => {
              pendingProfileUploadRef.current = session;
            },
            onProgress: setProfileUploadProgress,
            onStageChange: setProfileUploadStage,
          },
        );
        pendingProfileUploadRef.current = verifiedUpload.upload_session;
        payload.profile_image_upload_id = verifiedUpload.upload_id;
        setProfileUploadStage("SAVING");
      }

      stage = "PROFILE_UPDATE";
      const updatedProfile = await settingsService.updateProfile(payload);
      pendingProfileUploadRef.current = null;
      setProfileUploadStage("");

      setProfile(updatedProfile);
      setUser((currentUser) => currentUser ? {
        ...currentUser,
        first_name: updatedProfile.firstName,
        last_name: updatedProfile.lastName,
        full_name: updatedProfile.fullName,
        phone: updatedProfile.phone,
        profile_image: updatedProfile.profileImage,
      } : currentUser);

      return {
        success: true,
        data: updatedProfile,
      };
    } catch (error) {
      if (isInvalidProfileUpload(error)) {
        pendingProfileUploadRef.current = null;
      }
      console.warn("Profile update failed", {
        stage,
        status: safeHttpStatus(error),
      });
      const errorMessage = profileErrorMessage(error, stage);

      setProfileUpdateError(errorMessage);
      if (data.profile_image instanceof File) {
        setProfileUploadStage("FAILED");
      }

      return {
        success: false,
        error: errorMessage,
      };
    } finally {
      setProfileUpdating(false);
    }
  }, [setUser]);

  // ==========================================
  // CHANGE PASSWORD
  // ==========================================

  // const changePassword = useCallback(
  //   async (data) => {
  //     setPasswordChanging(true);
  //     setPasswordError(null);

  //     try {
  //       const response =
  //         await settingsService.changePassword(
  //           data,
  //         );

  //       return {
  //         success: true,
  //         data: response,
  //       };
  //     } catch (error) {
  //       console.error(
  //         "Failed to change password:",
  //         error,
  //       );

  //       const errorData =
  //         error?.response?.data;

  //       const errorMessage =
  //         errorData?.errors ||
  //         errorData?.message ||
  //         error?.message ||
  //         "Unable to change password.";

  //       setPasswordError(
  //         errorMessage,
  //       );

  //       return {
  //         success: false,
  //         error: errorMessage,
  //       };
  //     } finally {
  //       setPasswordChanging(false);
  //     }
  //   },
  //   [],
  // );
  const changePassword = useCallback(async (data) => {
    setPasswordChanging(true);
    setPasswordError(null);

    try {
      const response = await settingsService.changePassword(data);

      toast.success("Password updated successfully.");

      return {
        success: true,
        data: response,
      };
    } catch (error) {
      console.warn("Password change failed", { status: safeHttpStatus(error) });

      const errorData = error?.response?.data;

      const errorMessage =
        errorData?.errors ||
        errorData?.message ||
        error?.message ||
        "Unable to change password.";

      setPasswordError(errorMessage);

      return {
        success: false,
        error: errorMessage,
      };
    } finally {
      setPasswordChanging(false);
    }
  }, []);

  // ==========================================
  // REFRESH
  // ==========================================

  const refresh = useCallback(() => {
    return fetchProfile();
  }, [fetchProfile]);

  // ==========================================
  // RETURN
  // ==========================================

  return {
    profile,

    profileLoading,
    profileError,

    profileUpdating,
    profileUpdateError,
    profileUploadProgress,
    profileUploadStage,

    passwordChanging,
    passwordError,

    updateProfile,
    changePassword,

    refresh,
  };
}
