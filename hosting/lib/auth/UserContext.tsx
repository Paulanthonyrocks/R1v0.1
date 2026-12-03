import React, { createContext, useContext } from 'react';
import { UserRole } from '@/lib/auth/roles';
import { User, signOut, getAuth } from '@firebase/auth';
import { app } from '@/lib/firebase';
import { useAuth } from './AuthProvider';

interface UserContextValue {
  userRole: UserRole;
  user: User | null;
  token: string | null;
  loading: boolean;
  logout: () => Promise<void>;
}

const UserContext = createContext<UserContextValue>({
  userRole: UserRole.VIEWER,
  user: null,
  token: null,
  loading: true,
  logout: async () => {},
});

export const useUser = () => {
  return useContext(UserContext);
};

interface UserProviderProps {
  children: React.ReactNode;
}

const auth = getAuth(app);

export const UserProvider: React.FC<UserProviderProps> = ({ children }) => {
  const { user, token, userRole, loading } = useAuth();

  const logout = React.useCallback(async () => {
    await signOut(auth);
  }, []);

  const value = React.useMemo(() => ({
    userRole,
    user,
    token,
    loading,
    logout
  }), [userRole, user, token, loading, logout]);

  return (
    <UserContext.Provider value={value}>
      {children}
    </UserContext.Provider>
  );
};