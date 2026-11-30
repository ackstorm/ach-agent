// SPDX-License-Identifier: Apache-2.0

package controller

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"maps"
	"slices"

	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

// hashSecrets is an HMAC (salted with the owner's UID) over the named keys of the named
// Secrets: a rotated value changes it; a missing Secret hashes as missing. The digest is not
// reversible to the values. r should be uncached (the APIReader).
func hashSecrets(ctx context.Context, r client.Reader, namespace string, salt types.UID, refSecrets map[string][]string) (string, error) {
	want := map[string]map[string]struct{}{}
	for name, keys := range refSecrets {
		if want[name] == nil {
			want[name] = map[string]struct{}{}
		}
		for _, k := range keys {
			want[name][k] = struct{}{}
		}
	}
	mac := hmac.New(sha256.New, []byte(salt))
	for _, name := range slices.Sorted(maps.Keys(want)) {
		var s corev1.Secret
		if err := r.Get(ctx, types.NamespacedName{Namespace: namespace, Name: name}, &s); err != nil {
			if apierrors.IsNotFound(err) {
				mac.Write([]byte(name))
				mac.Write([]byte("\x00missing\x00"))
				continue
			}
			return "", err
		}
		for _, k := range slices.Sorted(maps.Keys(want[name])) {
			mac.Write([]byte(name))
			mac.Write([]byte{0})
			mac.Write([]byte(k))
			mac.Write([]byte{0})
			mac.Write(s.Data[k]) // absent key → nil bytes; content rotation still changes the mac
			mac.Write([]byte{0})
		}
	}
	return hex.EncodeToString(mac.Sum(nil))[:16], nil
}
