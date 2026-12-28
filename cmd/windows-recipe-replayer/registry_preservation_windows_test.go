//go:build windows

package main

import (
 "bytes"
 "errors"
 "os"
 "os/exec"
 "path/filepath"
 "testing"
)

// Only the explicitly admitted disposable fixture may use this fixed test key.
func TestRegistryPreservation(t *testing.T) {
 if os.Getenv("WINEBOT_FIXTURE_PERMIT")!="synthetic-ci" || os.Getenv("WINEBOT_FIXTURE_DISPOSABLE")!="1" {
  t.Skip("disposable fixture admission required")
 }
 r,err:=loadRecipe()
 if err!=nil{t.Fatal(err)}
 root:=t.TempDir()
 t.Setenv("APPDATA",root)
 dir,file,err:=fixturePath(r)
 if err!=nil{t.Fatal(err)}
 key:="HKCU\\"+r.RegistryKey
 reg:=func(args ...string) []byte {
  t.Helper()
  out,err:=exec.Command("reg.exe",args...).CombinedOutput()
  if err!=nil{t.Fatalf("independent registry query/mutation failed: %v",err)}
  return out
 }
 absent:=func(){
  t.Helper()
  if err:=requireAbsentKey(r);err!=nil{t.Fatal("fixture key absence unproved")}
  if _,err:=os.Lstat(dir);!errors.Is(err,os.ErrNotExist){t.Fatal("fixture directory absence unproved")}
 }
 snapshot:=func() []byte{t.Helper();return reg("query",key,"/s")}
 unchanged:=func(before []byte){
  t.Helper()
  if !bytes.Equal(before,snapshot()){t.Fatal("foreign registry state changed")}
 }
 fileUnchanged:=func(){
  t.Helper()
  b,err:=os.ReadFile(file)
  if err!=nil || !bytes.Equal(b,[]byte(r.FileContent)){t.Fatal("fixture file bytes changed")}
 }
 reject:=func(err error){t.Helper();if err==nil{t.Fatal("ambiguous state accepted")}}
 absent()
 // Missing parent must fail before registry reservation.
 t.Setenv("APPDATA",filepath.Join(root,"not-created"))
 reject(install(r))
 t.Setenv("APPDATA",root)
 absent()
 // A foreign key with no target value, then one with a wrong-type target.
 reg("add",key,"/v","Foreign","/t","REG_SZ","/d","preserve","/f")
 before:=snapshot()
 reject(install(r));unchanged(before)
 if _,err:=os.Lstat(dir);!errors.Is(err,os.ErrNotExist){t.Fatal("unexpected file effect")}
 reg("add",key,"/v",r.RegistryValueName,"/t","REG_DWORD","/d","7","/f")
 before=snapshot()
 reject(install(r));unchanged(before)
 if _,err:=os.Lstat(dir);!errors.Is(err,os.ErrNotExist){t.Fatal("unexpected file effect")}
 reg("delete",key,"/f")
 absent()
 if err:=install(r);err!=nil{t.Fatal(err)}
 before=snapshot()
 reject(install(r));unchanged(before);fileUnchanged()
 // Neither foreign value nor foreign child may disappear during uninstall.
 reg("add",key,"/v","Foreign","/t","REG_SZ","/d","preserve","/f")
 before=snapshot()
 reject(uninstall(r));unchanged(before);fileUnchanged()
 reg("delete",key,"/v","Foreign","/f")
 child:=key+"\\ForeignChild"
 reg("add",child,"/v","Foreign","/t","REG_SZ","/d","preserve","/f")
 before=snapshot()
 reject(uninstall(r));unchanged(before);fileUnchanged()
 reg("delete",child,"/f")
 if err:=uninstall(r);err!=nil{t.Fatal(err)}
 absent()
 t.Log("REGISTRY_GUARD stage=pass")
}
