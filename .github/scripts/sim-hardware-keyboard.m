// Detaches the Simulator's hardware keyboard from one booted device.
//
// Usage: sim-hardware-keyboard <device-udid> <developer-dir>
//
// Simulator.app reads its ConnectHardwareKeyboard setting and passes it to the device. CI runs
// no Simulator.app, so nothing passes it on, and the device keeps the hardware keyboard that it
// boots with: the app's UIKit then logs `_hardwareKeyboardAvailable = YES`. This calls the
// same CoreSimulator method that Simulator.app uses. CoreSimulator is a private framework, so
// the method is looked up at run time, and a missing method exits 2 instead of crashing.
#import <Foundation/Foundation.h>
#import <dlfcn.h>
#import <objc/message.h>

static const char *kCoreSimulator =
    "/Library/Developer/PrivateFrameworks/CoreSimulator.framework/CoreSimulator";

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc != 3) {
            fprintf(stderr, "usage: %s <device-udid> <developer-dir>\n", argv[0]);
            return 64;
        }
        if (!dlopen(kCoreSimulator, RTLD_NOW)) {
            fprintf(stderr, "cannot load CoreSimulator: %s\n", dlerror());
            return 2;
        }
        NSUUID *udid = [[NSUUID alloc] initWithUUIDString:@(argv[1])];
        NSString *developerDir = @(argv[2]);
        Class contextClass = NSClassFromString(@"SimServiceContext");
        SEL contextSel = sel_registerName("sharedServiceContextForDeveloperDir:error:");
        SEL setSel = sel_registerName("defaultDeviceSetWithError:");
        SEL devicesSel = sel_registerName("devicesByUDID");
        SEL keyboardSel = sel_registerName("setHardwareKeyboardEnabled:keyboardType:error:");
        if (!udid || !contextClass || ![contextClass respondsToSelector:contextSel]) {
            fprintf(stderr, "bad UDID, or CoreSimulator has no SimServiceContext\n");
            return 2;
        }
        NSError *error = nil;
        id context = ((id (*)(id, SEL, NSString *, NSError **))objc_msgSend)(
            contextClass, contextSel, developerDir, &error);
        id deviceSet = context ? ((id (*)(id, SEL, NSError **))objc_msgSend)(context, setSel, &error) : nil;
        NSDictionary *devices = deviceSet ? ((id (*)(id, SEL))objc_msgSend)(deviceSet, devicesSel) : nil;
        id device = devices[udid];
        if (!device) {
            fprintf(stderr, "device %s not found: %s\n", argv[1], error.description.UTF8String ?: "");
            return 1;
        }
        if (![device respondsToSelector:keyboardSel]) {
            fprintf(stderr, "this CoreSimulator has no %s\n", sel_getName(keyboardSel));
            return 2;
        }
        // BOOL enabled, uint8_t keyboard type (0 is the default type), NSError **.
        BOOL ok = ((BOOL (*)(id, SEL, BOOL, uint8_t, NSError **))objc_msgSend)(
            device, keyboardSel, NO, 0, &error);
        if (!ok) {
            fprintf(stderr, "setHardwareKeyboardEnabled failed: %s\n", error.description.UTF8String ?: "");
            return 1;
        }
        printf("hardware keyboard detached from %s\n", argv[1]);
        return 0;
    }
}
