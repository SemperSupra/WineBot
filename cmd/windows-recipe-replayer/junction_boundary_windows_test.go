//go:build windows

package main

import (
 "bytes"
 "os"
 "os/exec"
 "path/filepath"
 "testing"
)

// Native junction semantics are tested separately from Wine's implementation.
func TestNativeJunctionBoundary(t *testing.T) {
 if os.Getenv("WINEBOT_FIXTURE_PERMIT")!="synthetic-ci" || os.Getenv("WINEBOT_FIXTURE_DISPOSABLE")!="1" || os.Getenv("WINEBOT_NATIVE_JUNCTION_TEST")!="1" {
  t.Skip("native disposable fixture admission required")
 }
 r,err:=loadRecipe()
 if err!=nil{t.Fatal(err)}
 root:=t.TempDir()
 t.Setenv("APPDATA",root)
 dir,file,err:=fixturePath(r)
 if err!=nil{t.Fatal(err)}
 if err:=requireAbsentKey(r);err!=nil{t.Fatal(err)}
 junction:=func(alias,target string){
  t.Helper()
  if out,err:=exec.Command("cmd.exe","/d","/c","mklink","/J",alias,target).CombinedOutput();err!=nil{
   t.Fatalf("junction setup failed: %v (%s)",err,out)
  }
 }
 if err:=install(r);err!=nil{t.Fatal(err)}
 key:="HKCU\\"+r.RegistryKey
 snapshot:=func()[]byte{
  t.Helper()
  b,err:=exec.Command("reg.exe","query",key,"/s").CombinedOutput()
  if err!=nil{t.Fatal("independent registry query failed")}
  return b
 }
 before:=snapshot()
 foreign:=filepath.Join(root,"other")
 if err:=os.Rename(dir,foreign);err!=nil{t.Fatal(err)}
 junction(dir,foreign)
 // Positive control: normal file lookup really follows the junction.
 got,err:=os.ReadFile(file)
 if err!=nil || !bytes.Equal(got,[]byte(r.FileContent)){t.Fatal("junction traversal unproved")}
 if verify(r)==nil || uninstall(r)==nil{t.Fatal("junction accepted")}
 got,err=os.ReadFile(filepath.Join(foreign,r.FileName))
 if err!=nil || !bytes.Equal(got,[]byte(r.FileContent)) || !bytes.Equal(before,snapshot()){t.Fatal("foreign state changed")}
 if err:=os.Remove(dir);err!=nil{t.Fatal(err)}
 if err:=os.Rename(foreign,dir);err!=nil{t.Fatal(err)}
 if err:=uninstall(r);err!=nil{t.Fatal(err)}
 alias:=filepath.Join(root,"parent-alias")
 target:=filepath.Join(root,"parent-target")
 if err:=os.Mkdir(target,0700);err!=nil{t.Fatal(err)}
 junction(alias,target)
 t.Setenv("APPDATA",alias)
 if install(r)==nil{t.Fatal("parent junction accepted")}
 if err:=requireAbsentKey(r);err!=nil{t.Fatal(err)}
 entries,err:=os.ReadDir(target)
 if err!=nil || len(entries)!=0{t.Fatal("foreign parent changed")}
 if err:=os.Remove(alias);err!=nil{t.Fatal(err)}
 t.Log("JUNCTION_GUARD stage=pass")
}
