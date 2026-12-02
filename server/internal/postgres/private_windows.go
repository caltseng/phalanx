package postgres

import (
	"errors"

	"golang.org/x/sys/windows"
)

func restrictArtifact(path string) error {
	user, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		return errors.New("cannot determine private backup artifact owner")
	}
	descriptor, err := windows.SecurityDescriptorFromString("D:P(A;OICI;FA;;;" + user.User.Sid.String() + ")")
	if err != nil {
		return errors.New("cannot construct private backup artifact ACL")
	}
	acl, _, err := descriptor.DACL()
	if err != nil {
		return errors.New("cannot inspect private backup artifact ACL")
	}
	if err := windows.SetNamedSecurityInfo(path, windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, acl, nil); err != nil {
		return errors.New("cannot restrict backup artifact ACL")
	}
	return nil
}
